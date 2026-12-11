/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package controller

import (
	"context"
	"crypto/x509"
	"encoding/base64"
	"encoding/pem"
	"fmt"
	"time"

	"github.com/alicebob/miniredis/v2"
	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	"github.com/redis/go-redis/v9"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
	"github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/internal/builders"
)

// secretEnvOf is where a container's variables come from: "<Secret>/<key>" by name.
func secretEnvOf(container corev1.Container) map[string]string {
	env := map[string]string{}
	for _, variable := range container.Env {
		if from := variable.ValueFrom; from != nil && from.SecretKeyRef != nil {
			env[variable.Name] = from.SecretKeyRef.Name + "/" + from.SecretKeyRef.Key
		}
	}
	return env
}

// tlsEnv is the certificate variables of a pod whose certificate is in Secret `secret`,
// each from the key of its name, which holds the base64 of the PEM.
func tlsEnv(secret string) map[string]string {
	env := map[string]string{}
	for _, name := range []string{"CANYONOS_TLS_CA_CERT", "CANYONOS_TLS_CERT", "CANYONOS_TLS_KEY"} {
		env[name] = secret + "/" + name
	}
	return env
}

var _ = Describe("CanyonProject controller: internal TLS", func() {
	ctx := context.Background()
	var namespace string
	var counter int
	var rdb *redis.Client

	projects := func() *CanyonProjectReconciler {
		return &CanyonProjectReconciler{
			Client: k8sClient, Scheme: k8sClient.Scheme(), APIReader: k8sClient,
			OperatorNamespace: "canyonos-system", RedisImage: builders.RedisImage, ControllerImage: testControllerImage,
			RedisFor: func(context.Context, *canyonosv1alpha1.CanyonProject) (redis.Cmdable, error) {
				return rdb, nil
			},
			RedisLogin: (&ProjectRedis{Reader: k8sClient}).Login,
		}
	}
	agents := func() *CanyonAgentReconciler {
		return &CanyonAgentReconciler{
			Client: k8sClient, Scheme: k8sClient.Scheme(), APIReader: k8sClient,
			RedisFor: func(context.Context, *canyonosv1alpha1.CanyonProject) (redis.Cmdable, error) {
				return rdb, nil
			},
		}
	}
	get := func(obj client.Object, name string) {
		Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, obj)).To(Succeed())
	}
	reconcileProject := func() {
		_, err := projects().Reconcile(ctx, reconcile.Request{
			NamespacedName: types.NamespacedName{Namespace: namespace, Name: testProjectName},
		})
		Expect(err).NotTo(HaveOccurred())
	}
	// running reconciles a new project until its global controller and endpoint exist.
	running := func(mutate func(*canyonosv1alpha1.CanyonProject)) *canyonosv1alpha1.CanyonProject {
		project := validProject(testProjectName)
		project.Namespace = namespace
		if mutate != nil {
			mutate(project)
		}
		Expect(k8sClient.Create(ctx, project)).To(Succeed())
		reconcileProject()
		if project.Spec.Redis.Mode != redisExternal {
			redis := &appsv1.StatefulSet{}
			get(redis, builders.RedisName(testProjectName))
			redis.Status.Replicas, redis.Status.ReadyReplicas = 1, 1
			Expect(k8sClient.Status().Update(ctx, redis)).To(Succeed())
			reconcileProject()
		}
		get(project, testProjectName)
		return project
	}
	// certificateOf is the certificate in Secret `name`, checked against the CA in Secret
	// `caName`, and the variables its pods take: base64 of each PEM, which a core pinned
	// before the operator signed certificates decodes too.
	certificateOf := func(name, caName string) *x509.Certificate {
		ca, secret := &corev1.Secret{}, &corev1.Secret{}
		get(ca, caName)
		get(secret, name)
		for env, key := range map[string]string{
			"CANYONOS_TLS_CA_CERT": builders.TLSCAKey, "CANYONOS_TLS_CERT": builders.TLSCertKey,
			"CANYONOS_TLS_KEY": builders.TLSKeyKey,
		} {
			decoded, err := base64.StdEncoding.DecodeString(string(secret.Data[env]))
			Expect(err).NotTo(HaveOccurred(), "%s is base64", env)
			Expect(decoded).To(Equal(secret.Data[key]), "%s is the base64 of %s", env, key)
		}
		Expect(secret.Type).To(Equal(corev1.SecretTypeTLS))
		Expect(secret.Data).NotTo(HaveKey(builders.CAKeyKey), "a part's Secret never holds the CA's key")
		Expect(secret.Data[builders.TLSCAKey]).To(Equal(ca.Data[builders.TLSCAKey]))
		block, _ := pem.Decode(secret.Data[builders.TLSCertKey])
		Expect(block).NotTo(BeNil())
		cert, err := x509.ParseCertificate(block.Bytes)
		Expect(err).NotTo(HaveOccurred())
		roots := x509.NewCertPool()
		Expect(roots.AppendCertsFromPEM(ca.Data[builders.TLSCAKey])).To(BeTrue())
		_, err = cert.Verify(x509.VerifyOptions{Roots: roots, KeyUsages: []x509.ExtKeyUsage{x509.ExtKeyUsageAny}})
		Expect(err).NotTo(HaveOccurred())
		return cert
	}
	// certificate is the certificate in Secret `name`, checked against the project's CA.
	certificate := func(name string) *x509.Certificate {
		return certificateOf(name, builders.TLSCAName(testProjectName))
	}
	version := func(name string) string {
		secret := &corev1.Secret{}
		get(secret, name)
		return builders.SecretVersion(secret)
	}

	BeforeEach(func() {
		counter++
		namespace = fmt.Sprintf("tls-%d", counter)
		rdb = redis.NewClient(&redis.Options{Addr: miniredis.RunT(GinkgoT()).Addr()})
		Expect(k8sClient.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})).To(Succeed())
	})

	It("signs a certificate for each part with the project's own CA, and Redis takes only mutual TLS", func() {
		running(nil)

		ca := &corev1.Secret{}
		get(ca, builders.TLSCAName(testProjectName))
		Expect(ca.Data).To(HaveKey(builders.CAKeyKey))
		Expect(metav1.GetControllerOf(ca).Kind).To(Equal("CanyonProject"))

		Expect(certificate(builders.RedisTLSName(testProjectName)).DNSNames).To(ContainElements(
			"acme-canyonos-redis."+namespace+".svc", "acme-canyonos-redis-0.acme-canyonos-redis."+namespace+".svc", "localhost"))
		Expect(certificate(builders.GCTLSName(testProjectName)).DNSNames).To(ContainElement("acme-canyonos-gc." + namespace + ".svc"))
		endpoint := certificate(builders.EndpointTLSName(testProjectName))
		Expect(endpoint.VerifyHostname("acme-endpoint-0.acme-endpoint." + namespace + ".svc")).To(Succeed())
		Expect(endpoint.VerifyHostname("127.0.0.1")).To(Succeed(), "a pod's own processes dial its loopback")
		certificate(builders.ClientTLSName(testProjectName))

		config := &corev1.Secret{}
		get(config, builders.RedisName(testProjectName))
		Expect(string(config.Data[builders.RedisConfigKey])).To(And(
			ContainSubstring("port 0\n"), ContainSubstring("tls-port 6379\n"),
			ContainSubstring("tls-auth-clients yes\n")))

		redisSet := &appsv1.StatefulSet{}
		get(redisSet, builders.RedisName(testProjectName))
		pod := redisSet.Spec.Template
		Expect(pod.Annotations).To(HaveKeyWithValue(builders.TLSAnnotation, version(builders.RedisTLSName(testProjectName))))
		Expect(pod.Spec.Volumes).To(ContainElement(HaveField("VolumeSource.Secret.SecretName", builders.RedisTLSName(testProjectName))))
		Expect(pod.Spec.Containers[0].ReadinessProbe.Exec.Command).To(ContainElement("--tls"))

		gc := &appsv1.Deployment{}
		get(gc, builders.GCName(testProjectName))
		Expect(secretEnvOf(gc.Spec.Template.Spec.Containers[0])).To(haveEntries(tlsEnv(builders.GCTLSName(testProjectName))))
		Expect(gc.Spec.Template.Annotations).To(HaveKeyWithValue(builders.TLSAnnotation, version(builders.GCTLSName(testProjectName))))

		endpointSet := &appsv1.StatefulSet{}
		get(endpointSet, builders.EndpointWorkload(testProjectName))
		Expect(secretEnvOf(endpointSet.Spec.Template.Spec.Containers[0])).
			To(haveEntries(tlsEnv(builders.EndpointTLSName(testProjectName))))
	})

	It("keeps each certificate, signs one again for other names, and every one for a new CA", func() {
		running(nil)
		gcVersion := version(builders.GCTLSName(testProjectName))
		reconcileProject()
		Expect(version(builders.GCTLSName(testProjectName))).To(Equal(gcVersion), "a current certificate is kept")

		By("a certificate for other names is signed again")
		stale := &corev1.Secret{}
		get(stale, builders.EndpointTLSName(testProjectName))
		ca := &corev1.Secret{}
		get(ca, builders.TLSCAName(testProjectName))
		cert, key, err := builders.SignLeaf(ca.Data[builders.TLSCAKey], ca.Data[builders.CAKeyKey],
			[]string{"elsewhere.example"}, time.Now())
		Expect(err).NotTo(HaveOccurred())
		stale.Data[builders.TLSCertKey], stale.Data[builders.TLSKeyKey] = cert, key
		Expect(k8sClient.Update(ctx, stale)).To(Succeed())
		reconcileProject()
		Expect(certificate(builders.EndpointTLSName(testProjectName)).DNSNames).To(ContainElement("*.acme-endpoint." + namespace + ".svc"))

		By("deleting the CA rotates it: every part is signed again, and its pods restart")
		Expect(k8sClient.Delete(ctx, ca)).To(Succeed())
		reconcileProject()
		renewed := &corev1.Secret{}
		get(renewed, builders.TLSCAName(testProjectName))
		Expect(renewed.UID).NotTo(Equal(ca.UID))
		for _, name := range []string{
			builders.RedisTLSName(testProjectName), builders.GCTLSName(testProjectName), builders.EndpointTLSName(testProjectName), builders.ClientTLSName(testProjectName),
		} {
			certificate(name) // verifies against the new CA
		}
		gc := &appsv1.Deployment{}
		get(gc, builders.GCName(testProjectName))
		Expect(gc.Spec.Template.Annotations[builders.TLSAnnotation]).NotTo(Equal(gcVersion))
	})

	It("brings the redis.conf of an earlier release up to date, keeping its password", func() {
		project := validProject(testProjectName)
		project.Namespace = namespace
		Expect(k8sClient.Create(ctx, project)).To(Succeed())
		earlier := &corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: builders.RedisName(testProjectName), Namespace: namespace},
			Data: map[string][]byte{
				builders.RedisPasswordKey: []byte("kept"),
				builders.RedisConfigKey:   []byte("requirepass kept\nappendonly yes\n"),
			},
		}
		Expect(controllerutil.SetControllerReference(project, earlier, k8sClient.Scheme())).To(Succeed())
		Expect(k8sClient.Create(ctx, earlier)).To(Succeed())

		reconcileProject()

		secret := &corev1.Secret{}
		get(secret, builders.RedisName(testProjectName))
		Expect(string(secret.Data[builders.RedisPasswordKey])).To(Equal("kept"))
		Expect(string(secret.Data[builders.RedisConfigKey])).To(Equal(builders.RedisConfig("kept")))
		redisSet := &appsv1.StatefulSet{}
		get(redisSet, builders.RedisName(testProjectName))
		Expect(redisSet.Spec.Template.Annotations).To(
			HaveKeyWithValue(builders.ConfigHashAnnotation, builders.SecretVersion(secret)),
			"the new config rolls Redis")
	})

	It("gives each agent a certificate of its own, gone with the agent, and a database none", func() {
		running(nil)
		agent := validAgent(testAgentName)
		db := validAgent("acme-statedb")
		db.Spec.AgentName, db.Spec.Image, db.Spec.Type = testDatabaseAgent, testDatabaseImage, builders.TypeDatabase
		db.Spec.Database = &canyonosv1alpha1.DatabaseSpec{Port: 5432, MountPath: testDatabaseMount}
		for _, a := range []*canyonosv1alpha1.CanyonAgent{agent, db} {
			a.Namespace = namespace
			Expect(k8sClient.Create(ctx, a)).To(Succeed())
			_, err := agents().Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(a)})
			Expect(err).NotTo(HaveOccurred())
		}

		name := builders.AgentTLSName(agent)
		cert := certificate(name)
		Expect(cert.VerifyHostname("acme-helloagent-1.acme-helloagent." + namespace + ".svc")).To(Succeed())
		secret := &corev1.Secret{}
		get(secret, name)
		Expect(metav1.GetControllerOf(secret).Kind).To(Equal("CanyonAgent"))

		agentSet := &appsv1.StatefulSet{}
		get(agentSet, agent.Name)
		Expect(secretEnvOf(agentSet.Spec.Template.Spec.Containers[0])).To(haveEntries(tlsEnv(name)))
		Expect(agentSet.Spec.Template.Annotations).To(HaveKeyWithValue(builders.TLSAnnotation, version(name)))

		dbSet := &appsv1.StatefulSet{}
		get(dbSet, db.Name)
		Expect(dbSet.Spec.Template.Annotations).NotTo(HaveKey(builders.TLSAnnotation))
		err := k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: builders.AgentTLSName(db)},
			&corev1.Secret{})
		Expect(apierrors.IsNotFound(err)).To(BeTrue())
	})

	It("gives each of two projects in one namespace a CA and certificates of its own", func() {
		const other = "beta"
		running(nil)
		second := validProject(other)
		second.Namespace = namespace
		second.Spec.ProjectID = "6c1e2f3a-4b5c-4d6e-8f70-819203a4b5c6"
		Expect(k8sClient.Create(ctx, second)).To(Succeed())
		reconcileBeta := func() {
			_, err := projects().Reconcile(ctx, reconcile.Request{
				NamespacedName: types.NamespacedName{Namespace: namespace, Name: other},
			})
			Expect(err).NotTo(HaveOccurred())
		}
		reconcileBeta()
		redisSet := &appsv1.StatefulSet{}
		get(redisSet, builders.RedisName(other))
		redisSet.Status.Replicas, redisSet.Status.ReadyReplicas = 1, 1
		Expect(k8sClient.Status().Update(ctx, redisSet)).To(Succeed())
		reconcileBeta()

		first, beta := &corev1.Secret{}, &corev1.Secret{}
		get(first, builders.TLSCAName(testProjectName))
		get(beta, builders.TLSCAName(other))
		Expect(beta.Data[builders.TLSCAKey]).NotTo(Equal(first.Data[builders.TLSCAKey]), "a CA of its own")
		Expect(metav1.GetControllerOf(beta).Name).To(Equal(other))

		redis := &corev1.Secret{}
		get(redis, builders.RedisTLSName(other))
		Expect(redis.Data[builders.TLSCAKey]).To(Equal(beta.Data[builders.TLSCAKey]))
		gc := &appsv1.Deployment{}
		get(gc, builders.GCName(other))
		Expect(secretEnvOf(gc.Spec.Template.Spec.Containers[0])).To(haveEntries(tlsEnv(builders.GCTLSName(other))))
		endpoint := &corev1.Secret{}
		get(endpoint, builders.EndpointTLSName(other))
		block, _ := pem.Decode(endpoint.Data[builders.TLSCertKey])
		cert, err := x509.ParseCertificate(block.Bytes)
		Expect(err).NotTo(HaveOccurred())
		Expect(cert.VerifyHostname("beta-endpoint-0.beta-endpoint." + namespace + ".svc")).To(Succeed())
		Expect(cert.VerifyHostname("acme-endpoint-0.acme-endpoint."+namespace+".svc")).NotTo(Succeed(),
			"never the other project's endpoint")

		By("each project's agent gets a certificate for its own pods")
		for _, project := range []string{testProjectName, other} {
			agent := validAgent(builders.AgentName(project, "HelloAgent"))
			agent.Namespace, agent.Spec.ProjectRef = namespace, project
			Expect(k8sClient.Create(ctx, agent)).To(Succeed())
			_, err := agents().Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
			Expect(err).NotTo(HaveOccurred())
			cert := certificateOf(builders.AgentTLSName(agent), builders.TLSCAName(project))
			Expect(cert.VerifyHostname(agent.Name + "-0." + agent.Name + "." + namespace + ".svc")).To(Succeed())
		}
	})

	It("leaves a project on an external Redis without certificates", func() {
		running(func(p *canyonosv1alpha1.CanyonProject) {
			p.Spec.Redis.Mode = redisExternal
			p.Spec.Redis.Host = testExternalRedisHost
		})
		err := k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: builders.TLSCAName(testProjectName)}, &corev1.Secret{})
		Expect(apierrors.IsNotFound(err)).To(BeTrue())
		gc := &appsv1.Deployment{}
		get(gc, builders.GCName(testProjectName))
		Expect(secretEnvOf(gc.Spec.Template.Spec.Containers[0])).NotTo(HaveKey("CANYONOS_TLS_CERT"))
		Expect(gc.Spec.Template.Annotations).NotTo(HaveKey(builders.TLSAnnotation))
	})
})

// haveEntries matches a map holding every entry of `want`, whatever else it holds.
func haveEntries(want map[string]string) OmegaMatcher {
	matchers := make([]OmegaMatcher, 0, len(want))
	for key, value := range want {
		matchers = append(matchers, HaveKeyWithValue(key, value))
	}
	return And(matchers...)
}
