/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package controller

import (
	"context"
	"fmt"
	"time"

	"github.com/alicebob/miniredis/v2"
	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	"github.com/redis/go-redis/v9"
	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
	"github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/internal/builders"
	"github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/internal/redisstate"
)

const (
	testControllerImage   = "ghcr.io/canyoncodecoreai/canyonos-core:1.2.3"
	testExternalRedisHost = "redis.example.internal"
	testAPIKeyHashA       = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
	testAPIKeyHashB       = "60303ae22b998861bce3b28f33eec1be758a213c86c93c076dbe9f558c11c752"
)

// envOf is a container's literal environment by name.
func envOf(container corev1.Container) map[string]string {
	env := map[string]string{}
	for _, variable := range container.Env {
		env[variable.Name] = variable.Value
	}
	return env
}

// envtest runs an API server but no controllers, so a StatefulSet never gets pods;
// readiness is set by hand where a test needs it.
var _ = Describe("CanyonProject controller: Redis", func() {
	ctx := context.Background()
	var namespace string
	var counter int
	// rdb stands in for the project's Redis.
	var rdb *redis.Client
	// admin stands in for the project's Redis in a rotation.
	var admin *fakeRedisAdmin

	reconciler := func() *CanyonProjectReconciler {
		return &CanyonProjectReconciler{
			Client:            k8sClient,
			Scheme:            k8sClient.Scheme(),
			APIReader:         k8sClient,
			OperatorNamespace: "canyonos-system",
			RedisImage:        builders.RedisImage,
			ControllerImage:   testControllerImage,
			RedisFor: func(context.Context, *canyonosv1alpha1.CanyonProject) (redis.Cmdable, error) {
				return rdb, nil
			},
			RedisLogin: (&ProjectRedis{Reader: k8sClient}).Login,
			RedisAdmin: admin,
		}
	}
	reconcileProject := func() {
		_, err := reconciler().Reconcile(ctx, reconcile.Request{
			NamespacedName: types.NamespacedName{Namespace: namespace, Name: testProjectName},
		})
		Expect(err).NotTo(HaveOccurred())
	}
	get := func(obj client.Object, name string) {
		Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, obj)).To(Succeed())
	}
	markReady := func(name string) {
		statefulSet := &appsv1.StatefulSet{}
		get(statefulSet, name)
		statefulSet.Status.Replicas = 1
		statefulSet.Status.ReadyReplicas = 1
		Expect(k8sClient.Status().Update(ctx, statefulSet)).To(Succeed())
	}
	markRedisReady := func() { markReady(builders.RedisName(testProjectName)) }
	createProject := func(mutate func(*canyonosv1alpha1.CanyonProject)) {
		project := validProject(testProjectName)
		project.Namespace = namespace
		if mutate != nil {
			mutate(project)
		}
		Expect(k8sClient.Create(ctx, project)).To(Succeed())
	}

	BeforeEach(func() {
		counter++
		namespace = fmt.Sprintf("redis-%d", counter)
		rdb = redis.NewClient(&redis.Options{Addr: miniredis.RunT(GinkgoT()).Addr()})
		admin = &fakeRedisAdmin{}
		Expect(k8sClient.Create(ctx, &corev1.Namespace{
			ObjectMeta: metav1.ObjectMeta{Name: namespace},
		})).To(Succeed())
	})

	It("creates the Secret, StatefulSet, Service and NetworkPolicy, owned by the project", func() {
		createProject(nil)
		reconcileProject()

		secret := &corev1.Secret{}
		get(secret, builders.RedisName(testProjectName))
		seen := map[string]bool{}
		for _, user := range builders.RedisUsers {
			password := string(secret.Data[builders.RedisPasswordKey(user)])
			Expect(password).To(MatchRegexp(`^[0-9a-f]{64}$`), user)
			Expect(seen).NotTo(HaveKey(password), "every user has a password of its own")
			seen[password] = true
		}
		config := string(secret.Data[builders.RedisConfigKey])
		Expect(config).To(ContainSubstring("user default reset off\n"))
		Expect(config).NotTo(ContainSubstring(string(secret.Data[builders.RedisPasswordKey(builders.RedisUserAgent)])),
			"redis.conf holds only each password's SHA-256")

		By("the global controller signing in as its own user, with its own password")
		markRedisReady()
		reconcileProject()
		gc := &appsv1.Deployment{}
		get(gc, builders.GCName(testProjectName))
		env := gc.Spec.Template.Spec.Containers[0].Env
		Expect(env).To(ContainElement(corev1.EnvVar{Name: "CANYONOS_REDIS_USERNAME", Value: builders.RedisUserController}))
		Expect(env).To(ContainElement(HaveField("ValueFrom.SecretKeyRef.Key",
			builders.RedisPasswordKey(builders.RedisUserController))))

		for _, obj := range []client.Object{
			secret, &appsv1.StatefulSet{}, &corev1.Service{}, &networkingv1.NetworkPolicy{},
		} {
			get(obj, builders.RedisName(testProjectName))
			owners := obj.GetOwnerReferences()
			Expect(owners).To(HaveLen(1))
			Expect(owners[0].Kind).To(Equal("CanyonProject"))
			Expect(*owners[0].Controller).To(BeTrue())
		}
	})

	It("keeps the password across reconciles", func() {
		createProject(nil)
		reconcileProject()
		first := &corev1.Secret{}
		get(first, builders.RedisName(testProjectName))

		reconcileProject()
		second := &corev1.Secret{}
		get(second, builders.RedisName(testProjectName))
		Expect(second.Data).To(Equal(first.Data))
	})

	It("publishes the Redis address and reports not ready until Redis is", func() {
		createProject(nil)
		reconcileProject()

		project := &canyonosv1alpha1.CanyonProject{}
		get(project, testProjectName)
		Expect(project.Status.RedisAddress).To(Equal("acme-canyonos-redis." + namespace + ".svc:6379"))
		Expect(meta.IsStatusConditionFalse(project.Status.Conditions, ConditionRedisReady)).To(BeTrue())
		Expect(meta.IsStatusConditionFalse(project.Status.Conditions, ConditionReady)).To(BeTrue())

		markRedisReady()
		reconcileProject()
		get(project, testProjectName)
		Expect(meta.IsStatusConditionTrue(project.Status.Conditions, ConditionRedisReady)).To(BeTrue())
		// Not the whole project: its global controller is still to start.
		Expect(meta.IsStatusConditionFalse(project.Status.Conditions, ConditionReady)).To(BeTrue())
		Expect(project.Status.ObservedGeneration).To(Equal(project.Generation))
	})

	It("starts no global controller before Redis is ready", func() {
		createProject(nil)
		reconcileProject()

		err := k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: builders.GCName(testProjectName)},
			&appsv1.Deployment{})
		Expect(err).To(HaveOccurred())
		project := &canyonosv1alpha1.CanyonProject{}
		get(project, testProjectName)
		condition := meta.FindStatusCondition(project.Status.Conditions, ConditionControllerReady)
		Expect(condition.Reason).To(Equal("WaitingForRedis"))
	})

	It("then runs it with its own namespaced Role, and reports why it is not ready yet", func() {
		createProject(nil)
		reconcileProject()
		markRedisReady()
		reconcileProject()

		for _, obj := range []client.Object{
			&corev1.ServiceAccount{}, &rbacv1.Role{}, &rbacv1.RoleBinding{}, &appsv1.Deployment{},
		} {
			get(obj, builders.GCName(testProjectName))
			Expect(obj.GetOwnerReferences()).To(HaveLen(1))
		}
		deployment := &appsv1.Deployment{}
		get(deployment, builders.GCName(testProjectName))
		Expect(deployment.Spec.Template.Spec.Containers[0].Image).To(Equal(testControllerImage))
		// No CanyonOS API database to write telemetry to: set, and empty.
		Expect(deployment.Spec.Template.Spec.Containers[0].Env).To(ContainElement(
			corev1.EnvVar{Name: "DATABASE_URL"}))

		project := &canyonosv1alpha1.CanyonProject{}
		get(project, testProjectName)
		condition := meta.FindStatusCondition(project.Status.Conditions, ConditionControllerReady)
		Expect(condition.Reason).To(Equal("ConfigMissing"))

		Expect(k8sClient.Create(ctx, &corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Name: "canyonos-config", Namespace: namespace},
		})).To(Succeed())
		reconcileProject()
		get(project, testProjectName)
		condition = meta.FindStatusCondition(project.Status.Conditions, ConditionControllerReady)
		Expect(condition.Reason).To(Equal("Starting"))

		deployment.Status.Replicas = 1
		deployment.Status.ReadyReplicas = 1
		deployment.Status.AvailableReplicas = 1
		Expect(k8sClient.Status().Update(ctx, deployment)).To(Succeed())
		reconcileProject()
		get(project, testProjectName)
		Expect(meta.IsStatusConditionTrue(project.Status.Conditions, ConditionControllerReady)).To(BeTrue())
		// Not the whole project: its endpoint is still to start.
		Expect(meta.IsStatusConditionFalse(project.Status.Conditions, ConditionReady)).To(BeTrue())

		markReady(builders.EndpointWorkload(testProjectName))
		reconcileProject()
		get(project, testProjectName)
		Expect(meta.IsStatusConditionTrue(project.Status.Conditions, ConditionEndpointReady)).To(BeTrue())
		Expect(meta.IsStatusConditionTrue(project.Status.Conditions, ConditionReady)).To(BeTrue())
	})

	It("starts no endpoint before Redis is ready", func() {
		createProject(nil)
		reconcileProject()

		err := k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: builders.EndpointWorkload(testProjectName)},
			&appsv1.StatefulSet{})
		Expect(apierrors.IsNotFound(err)).To(BeTrue())
		project := &canyonosv1alpha1.CanyonProject{}
		get(project, testProjectName)
		condition := meta.FindStatusCondition(project.Status.Conditions, ConditionEndpointReady)
		Expect(condition.Reason).To(Equal("WaitingForRedis"))
	})

	It("then runs the endpoint behind its headless Service, and deletes the HTTP Service and Ingress it had", func() {
		createProject(nil)
		project := &canyonosv1alpha1.CanyonProject{}
		get(project, testProjectName)
		leftovers := []client.Object{
			&corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: builders.EndpointName(testProjectName), Namespace: namespace},
				Spec: corev1.ServiceSpec{Ports: []corev1.ServicePort{{Port: 8080}}}},
			&networkingv1.Ingress{ObjectMeta: metav1.ObjectMeta{Name: builders.EndpointName(testProjectName), Namespace: namespace},
				Spec: networkingv1.IngressSpec{DefaultBackend: &networkingv1.IngressBackend{
					Service: &networkingv1.IngressServiceBackend{
						Name: builders.EndpointName(testProjectName), Port: networkingv1.ServiceBackendPort{Number: 8080}},
				}}},
		}
		for _, obj := range leftovers {
			Expect(controllerutil.SetControllerReference(project, obj, k8sClient.Scheme())).To(Succeed())
			Expect(k8sClient.Create(ctx, obj)).To(Succeed())
		}
		reconcileProject()
		markRedisReady()
		reconcileProject()

		headless := &corev1.Service{}
		get(headless, builders.EndpointWorkload(testProjectName))
		Expect(headless.Spec.ClusterIP).To(Equal(corev1.ClusterIPNone))
		statefulSet := &appsv1.StatefulSet{}
		get(statefulSet, builders.EndpointWorkload(testProjectName))
		container := statefulSet.Spec.Template.Spec.Containers[0]
		Expect(container.Image).To(Equal(testControllerImage))
		Expect(container.Ports).To(HaveLen(2))
		Expect(container.Ports).NotTo(ContainElement(HaveField("Name", "http")))
		expectEnvKeepsContract("endpoint", container.Env, nil)
		for _, obj := range []client.Object{headless, statefulSet} {
			Expect(obj.GetOwnerReferences()).To(HaveLen(1))
			Expect(obj.GetOwnerReferences()[0].Kind).To(Equal("CanyonProject"))
		}
		for _, obj := range leftovers {
			err := k8sClient.Get(ctx, client.ObjectKeyFromObject(obj), obj)
			Expect(apierrors.IsNotFound(err)).To(BeTrue(), "%T %s", obj, obj.GetName())
		}

		get(project, testProjectName)
		Expect(meta.FindStatusCondition(project.Status.Conditions, ConditionEndpointReady).Reason).To(Equal("Starting"))
	})

	It("restarts the global controller and the endpoint with a rotated Redis password", func() {
		createProject(nil)
		reconcileProject()
		markRedisReady()
		reconcileProject()
		logins := func() (string, string) {
			gc, endpoint := &appsv1.Deployment{}, &appsv1.StatefulSet{}
			get(gc, builders.GCName(testProjectName))
			get(endpoint, builders.EndpointWorkload(testProjectName))
			return gc.Spec.Template.Annotations[builders.RedisLoginAnnotation],
				endpoint.Spec.Template.Annotations[builders.RedisLoginAnnotation]
		}
		gcBefore, endpointBefore := logins()
		Expect(gcBefore).NotTo(BeEmpty())
		Expect(endpointBefore).To(Equal(gcBefore))

		By("deleting the password Secret, which rotates it")
		secret := &corev1.Secret{}
		get(secret, builders.RedisName(testProjectName))
		Expect(k8sClient.Delete(ctx, secret)).To(Succeed())
		reconcileProject()

		gcAfter, endpointAfter := logins()
		Expect(gcAfter).NotTo(Equal(gcBefore))
		Expect(endpointAfter).To(Equal(gcAfter))
	})

	// A rotation asked for on the project, as `canyonos rotate-redis-password` asks.
	askRotation := func(request string) {
		project := &canyonosv1alpha1.CanyonProject{}
		get(project, testProjectName)
		if project.Annotations == nil {
			project.Annotations = map[string]string{}
		}
		project.Annotations[builders.RotateRedisPasswordAnnotation] = request
		Expect(k8sClient.Update(ctx, project)).To(Succeed())
	}
	rotation := func() *canyonosv1alpha1.RedisPasswordRotationStatus {
		project := &canyonosv1alpha1.CanyonProject{}
		get(project, testProjectName)
		condition := meta.FindStatusCondition(project.Status.Conditions, ConditionRedisPasswordRotated)
		Expect(condition).NotTo(BeNil())
		Expect(condition.Reason).To(Equal(string(project.Status.RedisPasswordRotation.State)))
		return project.Status.RedisPasswordRotation
	}
	redisAndGC := func() (string, string) {
		redisSet, gc := &appsv1.StatefulSet{}, &appsv1.Deployment{}
		get(redisSet, builders.RedisName(testProjectName))
		get(gc, builders.GCName(testProjectName))
		return redisSet.Spec.Template.Annotations[builders.ConfigHashAnnotation],
			gc.Spec.Template.Annotations[builders.RedisLoginAnnotation]
	}

	It("rotates every user's password without restarting Redis: both accepted while pods move, then the new one", func() {
		createProject(nil)
		reconcileProject()
		markRedisReady()
		reconcileProject()
		secret := &corev1.Secret{}
		get(secret, builders.RedisName(testProjectName))
		old := builders.RedisCurrent(secret)
		hashBefore, loginBefore := redisAndGC()

		By("starting it: Redis takes each new password beside the old, and the pods move to the new ones")
		askRotation("r1")
		reconcileProject()
		get(secret, builders.RedisName(testProjectName))
		next := builders.RedisCurrent(secret)
		both, alone := builders.RedisPasswordsByUser{}, builders.RedisPasswordsByUser{}
		for _, user := range builders.RedisUsers {
			Expect(next[user]).NotTo(BeEmpty(), user)
			Expect(next[user]).NotTo(Equal(old[user]), user)
			Expect(string(secret.Data[builders.RedisPreviousPasswordKey(user)])).To(Equal(old[user]), user)
			both[user] = []string{old[user], next[user]}
			alone[user] = []string{next[user]}
		}
		Expect(string(secret.Data[builders.RedisConfigKey])).To(Equal(builders.RedisConfig(both)))
		Expect(admin.accepted).To(Equal([]builders.RedisPasswordsByUser{both}))
		Expect(admin.closedOlderThan).To(BeEmpty(), "no connection closed while both work")
		hashDuring, loginDuring := redisAndGC()
		Expect(hashDuring).To(Equal(hashBefore), "Redis must not restart")
		Expect(loginDuring).NotTo(Equal(loginBefore))
		Expect(*rotation()).To(Equal(canyonosv1alpha1.RedisPasswordRotationStatus{
			Request: "r1", State: canyonosv1alpha1.RedisPasswordRotating,
			Message: "Redis accepts the new passwords; the project's pods move to them",
		}))

		By("finishing once no pod uses an old password: Redis accepts the new ones alone")
		reconcileProject()
		get(secret, builders.RedisName(testProjectName))
		Expect(builders.RedisRotating(secret)).To(BeFalse())
		Expect(string(secret.Data[builders.RedisConfigKey])).To(Equal(builders.RedisConfig(alone)))
		Expect(admin.accepted[len(admin.accepted)-1]).To(Equal(alone))
		Expect(admin.closedOlderThan).To(HaveLen(1), "connections made with the old passwords are closed")
		Expect(admin.closedUsers).To(Equal([]string{builders.RedisUserDashboard}),
			"and the dashboard's, which used its old password after the rotation began")
		hashAfter, loginAfter := redisAndGC()
		Expect(hashAfter).To(Equal(hashBefore), "Redis must not restart")
		Expect(loginAfter).To(Equal(loginDuring), "the pods restart once")
		Expect(rotation().Request).To(Equal("r1"))
		Expect(rotation().State).To(Equal(canyonosv1alpha1.RedisPasswordRotated))

		By("doing nothing more for the same request")
		calls := len(admin.accepted)
		reconcileProject()
		Expect(admin.accepted).To(HaveLen(calls))

		By("reporting it rotated when the reconcile that ended it failed before saving the status")
		project := &canyonosv1alpha1.CanyonProject{}
		get(project, testProjectName)
		project.Status.RedisPasswordRotation.State = canyonosv1alpha1.RedisPasswordRotating
		Expect(k8sClient.Status().Update(ctx, project)).To(Succeed())
		reconcileProject()
		Expect(rotation().State).To(Equal(canyonosv1alpha1.RedisPasswordRotated))
		Expect(admin.accepted).To(HaveLen(calls), "nothing more for Redis")

		By("having a Redis that restarted on the old redis.conf accept the new passwords alone again")
		admin.restarted = true
		reconcileProject()
		Expect(admin.accepted).To(HaveLen(calls + 1))
		Expect(admin.accepted[calls]).To(Equal(alone))

		By("setting the passwords on a Redis whose older redis.conf refuses the operator ACL GETUSER")
		admin.refuseGetUser = true
		reconcileProject()
		Expect(admin.accepted).To(HaveLen(calls + 2))
		Expect(admin.accepted[calls+1]).To(Equal(alone))
		Expect(admin.refuseGetUser).To(BeFalse(), "setting the operator's rules grants it ACL GETUSER")
	})

	It("checks Redis's passwords at most once a minute, and again once a restarted Redis is ready", func() {
		createProject(nil)
		reconcileProject()
		markRedisReady()
		r := reconciler()
		reconcileWith := func() {
			_, err := r.Reconcile(ctx, reconcile.Request{
				NamespacedName: types.NamespacedName{Namespace: namespace, Name: testProjectName},
			})
			Expect(err).NotTo(HaveOccurred())
		}
		reconcileWith()
		Expect(admin.checks).To(Equal(1))

		By("not checking again within the minute")
		reconcileWith()
		Expect(admin.checks).To(Equal(1))

		By("checking again once a Redis that was not ready is")
		statefulSet := &appsv1.StatefulSet{}
		get(statefulSet, builders.RedisName(testProjectName))
		statefulSet.Status.ReadyReplicas = 0
		Expect(k8sClient.Status().Update(ctx, statefulSet)).To(Succeed())
		reconcileWith()
		Expect(admin.checks).To(Equal(1))
		markRedisReady()
		reconcileWith()
		Expect(admin.checks).To(Equal(2))
	})

	It("keeps the old password while a pod still uses it, and says why it cannot start", func() {
		createProject(nil)
		reconcileProject()
		markRedisReady()
		reconcileProject()
		_, loginBefore := redisAndGC()
		askRotation("r2")
		reconcileProject()

		By("a pod on the old password, and one with no node to run on")
		pod := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{
				Name: "helloagent-0", Namespace: namespace,
				Labels:      map[string]string{builders.LabelProject: testProjectName},
				Annotations: map[string]string{builders.RedisLoginAnnotation: loginBefore},
			},
			Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "agent", Image: "agent:test"}}},
		}
		Expect(k8sClient.Create(ctx, pod)).To(Succeed())
		pod.Status.Conditions = []corev1.PodCondition{{
			Type: corev1.PodScheduled, Status: corev1.ConditionFalse,
			Reason: corev1.PodReasonUnschedulable, Message: "0/1 nodes are available: 1 Insufficient cpu.",
		}}
		Expect(k8sClient.Status().Update(ctx, pod)).To(Succeed())
		reconcileProject()
		Expect(rotation().State).To(Equal(canyonosv1alpha1.RedisPasswordStalled))
		Expect(rotation().Message).To(ContainSubstring("1 pod(s) still use an old password"))
		Expect(rotation().Message).To(ContainSubstring("Insufficient cpu"))
		secret := &corev1.Secret{}
		get(secret, builders.RedisName(testProjectName))
		Expect(builders.RedisRotating(secret)).To(BeTrue(), "the old passwords stay valid")

		By("finishing once that pod is gone")
		Expect(k8sClient.Delete(ctx, pod, client.GracePeriodSeconds(0))).To(Succeed())
		Eventually(func() error {
			return k8sClient.Get(ctx, client.ObjectKeyFromObject(pod), &corev1.Pod{})
		}).Should(Satisfy(apierrors.IsNotFound))
		reconcileProject()
		Expect(rotation().State).To(Equal(canyonosv1alpha1.RedisPasswordRotated))
	})

	It("restarts the global controller when the password of an external Redis changes in place", func() {
		Expect(k8sClient.Create(ctx, &corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: "elasticache", Namespace: namespace},
			Data:       map[string][]byte{builders.ExternalRedisPasswordKey: []byte("first-password")},
		})).To(Succeed())
		createProject(func(p *canyonosv1alpha1.CanyonProject) {
			p.Spec.Redis.Mode = redisExternal
			p.Spec.Redis.Host = testExternalRedisHost
			p.Spec.Redis.PasswordSecretRef = "elasticache"
		})
		reconcileProject()
		login := func() string {
			gc := &appsv1.Deployment{}
			get(gc, builders.GCName(testProjectName))
			return gc.Spec.Template.Annotations[builders.RedisLoginAnnotation]
		}
		before := login()
		Expect(before).NotTo(BeEmpty())

		By("the customer changing the password in their Secret")
		secret := &corev1.Secret{}
		get(secret, "elasticache")
		secret.Data[builders.ExternalRedisPasswordKey] = []byte("second-password")
		Expect(k8sClient.Update(ctx, secret)).To(Succeed())
		reconcileProject()

		after := login()
		Expect(after).NotTo(Equal(before))
		Expect(after).NotTo(ContainSubstring("password"))
	})

	It("marks no login on the global controller of an external Redis without a password", func() {
		createProject(func(p *canyonosv1alpha1.CanyonProject) {
			p.Spec.Redis.Mode = redisExternal
			p.Spec.Redis.Host = testExternalRedisHost
		})
		reconcileProject()

		gc := &appsv1.Deployment{}
		get(gc, builders.GCName(testProjectName))
		Expect(gc.Spec.Template.Annotations).NotTo(HaveKey(builders.RedisLoginAnnotation))
	})

	runGC := func() {
		reconcileProject()
		markRedisReady()
		reconcileProject()
	}

	apiKeyHash := func() string {
		secret := &corev1.Secret{}
		get(secret, builders.APIKeyName(testProjectName))
		return string(secret.Data[builders.APIKeyHashKey])
	}
	apiKeyVersion := func() string {
		gc := &appsv1.Deployment{}
		get(gc, builders.GCName(testProjectName))
		return gc.Spec.Template.Annotations[builders.APIKeyAnnotation]
	}

	It("hands the global controller the project's API key hash from its Secret", func() {
		createProject(func(p *canyonosv1alpha1.CanyonProject) {
			p.Spec.Auth = &canyonosv1alpha1.AuthSpec{APIKeyHash: testAPIKeyHashA}
		})
		runGC()

		Expect(apiKeyHash()).To(Equal(testAPIKeyHashA))
		gc := &appsv1.Deployment{}
		get(gc, builders.GCName(testProjectName))
		var source *corev1.EnvVarSource
		for _, variable := range gc.Spec.Template.Spec.Containers[0].Env {
			if variable.Name == builders.EnvAPIKeyHash {
				Expect(variable.Value).To(BeEmpty())
				source = variable.ValueFrom
			}
		}
		Expect(source).NotTo(BeNil())
		Expect(source.SecretKeyRef.Name).To(Equal(builders.APIKeyName(testProjectName)))
		Expect(source.SecretKeyRef.Key).To(Equal(builders.APIKeyHashKey))
	})

	It("gives a project with no spec.auth an empty hash: its endpoint is open", func() {
		createProject(nil)
		runGC()

		Expect(apiKeyHash()).To(BeEmpty())
	})

	It("rolls a new key out to the global controller on the next reconcile", func() {
		createProject(func(p *canyonosv1alpha1.CanyonProject) {
			p.Spec.Auth = &canyonosv1alpha1.AuthSpec{APIKeyHash: testAPIKeyHashA}
		})
		runGC()
		before := apiKeyVersion()
		Expect(before).NotTo(BeEmpty())

		By("the next deploy with key B instead")
		project := &canyonosv1alpha1.CanyonProject{}
		get(project, testProjectName)
		project.Spec.Auth.APIKeyHash = testAPIKeyHashB
		Expect(k8sClient.Update(ctx, project)).To(Succeed())
		reconcileProject()

		Expect(apiKeyHash()).To(Equal(testAPIKeyHashB))
		Expect(apiKeyVersion()).NotTo(Equal(before))
	})

	It("writes the endpoint's replica and routes it beside the agents", func() {
		createProject(nil)
		reconcileProject()
		markRedisReady()
		agent := validAgent(testAgentName)
		agent.Namespace = namespace
		Expect(k8sClient.Create(ctx, agent)).To(Succeed())

		pod := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{
				Name: builders.EndpointWorkload(testProjectName) + "-0", Namespace: namespace,
				Labels: map[string]string{builders.LabelName: builders.WorkloadComponent, builders.LabelProject: testProjectName},
			},
			Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "endpoint", Image: testControllerImage}}},
		}
		Expect(k8sClient.Create(ctx, pod)).To(Succeed())
		setPodReady(pod, true)
		reconcileProject()

		address := fmt.Sprintf("acme-endpoint-0.acme-endpoint.%s.svc:%d", namespace, redisstate.ReplicaPort)
		Expect(rdb.HGet(ctx, redisstate.ReplicaKey("endpoint", string(pod.UID)), "address").Val()).To(Equal(address))
		expectRecordKeepsContract(rdb.HGetAll(ctx, redisstate.ReplicaKey("endpoint", string(pod.UID))).Val())
		Expect(rdb.SMembers(ctx, redisstate.AgentsKey).Val()).To(ConsistOf("endpoint", "HelloAgent"))
		Expect(rdb.HGet(ctx, redisstate.AddressesKey, "endpoint").Val()).To(Equal(redisstate.AddressesJSON([]string{address})))

		Expect(reconciler().endpointOfPod(ctx, pod)).To(ConsistOf(
			reconcile.Request{NamespacedName: client.ObjectKey{Namespace: namespace, Name: testProjectName}},
		))
		agentPod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{
			builders.LabelName: testAgentName, builders.LabelProject: testProjectName,
		}}}
		Expect(reconciler().endpointOfPod(ctx, agentPod)).To(BeEmpty())
	})

	It("leaves alone a customer's Ingress that happens to share the name", func() {
		Expect(k8sClient.Create(ctx, &networkingv1.Ingress{
			ObjectMeta: metav1.ObjectMeta{Name: builders.EndpointName(testProjectName), Namespace: namespace},
			Spec: networkingv1.IngressSpec{DefaultBackend: &networkingv1.IngressBackend{
				Service: &networkingv1.IngressServiceBackend{Name: "web", Port: networkingv1.ServiceBackendPort{Number: 80}},
			}},
		})).To(Succeed())
		createProject(nil)
		reconcileProject()
		markRedisReady()
		reconcileProject()

		get(&networkingv1.Ingress{}, builders.EndpointName(testProjectName))
	})

	It("takes a deleted project down in order: endpoint, agents, their pods, then Redis", func() {
		createProject(nil)
		reconcileProject()
		markRedisReady()
		reconcileProject()
		project := &canyonosv1alpha1.CanyonProject{}
		get(project, testProjectName)
		Expect(project.Finalizers).To(ContainElement(Finalizer))

		agents := &CanyonAgentReconciler{
			Client: k8sClient, Scheme: k8sClient.Scheme(), APIReader: k8sClient, RedisFor: reconciler().RedisFor,
		}
		agent := validAgent(testAgentName)
		agent.Namespace = namespace
		Expect(k8sClient.Create(ctx, agent)).To(Succeed())
		_, err := agents.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
		Expect(err).NotTo(HaveOccurred())
		// A replica still draining, held by a finalizer as a kubelet would hold it.
		pod := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{
				Name: testAgentName + "-0", Namespace: namespace, Finalizers: []string{"test.canyoncode.ai/draining"},
				Labels: map[string]string{builders.LabelAgent: testAgentName, builders.LabelProject: testProjectName,
					builders.LabelName: testAgentName},
			},
			Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: testContainer, Image: testAgentImage}}},
		}
		Expect(k8sClient.Create(ctx, pod)).To(Succeed())

		Expect(k8sClient.Delete(ctx, project)).To(Succeed())
		result, err := reconciler().Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(project)})
		Expect(err).NotTo(HaveOccurred())
		Expect(result.RequeueAfter).To(BeNumerically(">", 0))
		err = k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: builders.EndpointWorkload(testProjectName)}, &appsv1.StatefulSet{})
		Expect(apierrors.IsNotFound(err)).To(BeTrue(), "the endpoint goes first")
		get(agent, testAgentName)
		Expect(agent.DeletionTimestamp).NotTo(BeNil(), "then the project's agents")
		get(&appsv1.StatefulSet{}, builders.RedisName(testProjectName))

		By("the agent is unrouted but held while its pod drains, so Redis stays")
		Expect(k8sClient.Delete(ctx, pod)).To(Succeed())
		_, err = agents.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
		Expect(err).NotTo(HaveOccurred())
		get(agent, testAgentName)
		result, err = reconciler().Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(project)})
		Expect(err).NotTo(HaveOccurred())
		Expect(result.RequeueAfter).To(BeNumerically(">", 0))
		get(project, testProjectName)
		Expect(meta.FindStatusCondition(project.Status.Conditions, ConditionReady).Reason).To(Equal("Deleting"))
		get(&appsv1.StatefulSet{}, builders.RedisName(testProjectName))

		By("once the pod is gone, the agent is released, then Redis cleaned and the project released")
		get(pod, pod.Name)
		pod.Finalizers = nil
		Expect(k8sClient.Update(ctx, pod)).To(Succeed())
		_, err = agents.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
		Expect(err).NotTo(HaveOccurred())
		err = k8sClient.Get(ctx, client.ObjectKeyFromObject(agent), &canyonosv1alpha1.CanyonAgent{})
		Expect(apierrors.IsNotFound(err)).To(BeTrue())
		_, err = reconciler().Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(project)})
		Expect(err).NotTo(HaveOccurred())
		Expect(rdb.Exists(ctx, redisstate.AgentsKey, redisstate.AddressesKey).Val()).To(BeZero())
		err = k8sClient.Get(ctx, client.ObjectKeyFromObject(project), &canyonosv1alpha1.CanyonProject{})
		Expect(apierrors.IsNotFound(err)).To(BeTrue())
	})

	It("releases a deleted project at once when its own Redis is being deleted", func() {
		createProject(nil)
		reconcileProject()
		markRedisReady()
		reconcileProject()
		project := &canyonosv1alpha1.CanyonProject{}
		get(project, testProjectName)
		redisBeingDeleted(namespace)

		// A namespace's deletion takes the Redis password Secret away too: every login fails.
		deleting := reconciler()
		deleting.RedisFor = func(context.Context, *canyonosv1alpha1.CanyonProject) (redis.Cmdable, error) {
			return nil, fmt.Errorf("the Redis password Secret %s/canyonos-redis does not exist", namespace)
		}
		Expect(k8sClient.Delete(ctx, project)).To(Succeed())
		_, err := deleting.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(project)})
		Expect(err).NotTo(HaveOccurred())
		err = k8sClient.Get(ctx, client.ObjectKeyFromObject(project), &canyonosv1alpha1.CanyonProject{})
		Expect(apierrors.IsNotFound(err)).To(BeTrue())
	})

	It("deletes Redis's disk with the project", func() {
		createProject(nil)
		reconcileProject()
		statefulSet := &appsv1.StatefulSet{}
		get(statefulSet, builders.RedisName(testProjectName))
		Expect(statefulSet.Spec.PersistentVolumeClaimRetentionPolicy.WhenDeleted).
			To(Equal(appsv1.DeletePersistentVolumeClaimRetentionPolicyType))
	})

	It("never takes over an object of the same name it did not create", func() {
		Expect(k8sClient.Create(ctx, &corev1.Service{
			ObjectMeta: metav1.ObjectMeta{Name: builders.RedisName(testProjectName), Namespace: namespace,
				Labels: map[string]string{"team": "payments"}},
			Spec: corev1.ServiceSpec{Ports: []corev1.ServicePort{{Port: 6379}}},
		})).To(Succeed())
		createProject(nil)
		_, err := reconciler().Reconcile(ctx, reconcile.Request{
			NamespacedName: types.NamespacedName{Namespace: namespace, Name: testProjectName},
		})
		Expect(err).To(MatchError(ContainSubstring("not managed by CanyonOS")))

		service := &corev1.Service{}
		get(service, builders.RedisName(testProjectName))
		Expect(service.OwnerReferences).To(BeEmpty())
		Expect(service.Labels).To(Equal(map[string]string{"team": "payments"}))
	})

	It("runs two projects side by side in one namespace, sharing no object", func() {
		const second = "acme-stage-bob"
		createProject(nil)
		other := validProject(second)
		other.Namespace = namespace
		other.Spec.ProjectID = "00000000-0000-4000-8000-000000000012"
		Expect(k8sClient.Create(ctx, other)).To(Succeed())
		reconcileBoth := func() {
			for _, name := range []string{testProjectName, second} {
				_, err := reconciler().Reconcile(ctx, reconcile.Request{
					NamespacedName: types.NamespacedName{Namespace: namespace, Name: name},
				})
				Expect(err).NotTo(HaveOccurred())
			}
		}
		reconcileBoth()
		markReady(builders.RedisName(testProjectName))
		markReady(builders.RedisName(second))
		reconcileBoth()

		for _, name := range []string{testProjectName, second} {
			owned := map[string]client.Object{
				builders.RedisName(name):        &appsv1.StatefulSet{},
				builders.EndpointWorkload(name): &appsv1.StatefulSet{},
				builders.GCName(name):           &appsv1.Deployment{},
				builders.APIKeyName(name):       &corev1.Secret{},
				builders.PodsPolicyName(name):   &networkingv1.NetworkPolicy{},
			}
			for _, service := range []string{builders.RedisName(name), builders.EndpointWorkload(name)} {
				get(&corev1.Service{}, service)
			}
			for objectName, obj := range owned {
				get(obj, objectName)
				Expect(obj.GetOwnerReferences()[0].Name).To(Equal(name), objectName)
				Expect(obj.GetLabels()[builders.LabelProject]).To(Equal(name), objectName)
			}
			redis := &corev1.Service{}
			get(redis, builders.RedisName(name))
			Expect(redis.Spec.Selector).To(HaveKeyWithValue(builders.LabelProject, name))
			gc := &rbacv1.RoleBinding{}
			get(gc, builders.GCName(name))
			Expect(gc.Subjects[0].Name).To(Equal(builders.GCName(name)))

			project := &canyonosv1alpha1.CanyonProject{}
			get(project, name)
			Expect(project.Finalizers).To(ContainElement(Finalizer))
			Expect(meta.IsStatusConditionTrue(project.Status.Conditions, ConditionRedisReady)).To(BeTrue(), name)
		}
	})

	It("admits the project's own pods to each other, its endpoint's included", func() {
		createProject(nil)
		reconcileProject()
		policy := &networkingv1.NetworkPolicy{}
		get(policy, builders.PodsPolicyName(testProjectName))
		Expect(policy.Spec.PodSelector.MatchLabels).To(Equal(map[string]string{builders.LabelProject: testProjectName}))
		Expect(policy.Spec.PodSelector.MatchExpressions).To(BeEmpty())
		Expect(policy.Spec.Ingress[0].From[0].PodSelector.MatchLabels).To(Equal(
			map[string]string{builders.LabelProject: testProjectName}))
	})

	It("moves a project made when a namespace ran one project to names of its own", func() {
		createProject(nil)
		project := &canyonosv1alpha1.CanyonProject{}
		get(project, testProjectName)
		// What the operator made for it before, all controlled by it.
		labels := func(component string) map[string]string {
			return builders.ProjectLabels(project, component)
		}
		objMeta := func(name, component string) metav1.ObjectMeta {
			return metav1.ObjectMeta{Name: name, Namespace: namespace, Labels: labels(component)}
		}
		selector := &metav1.LabelSelector{MatchLabels: map[string]string{"legacy": "yes"}}
		statefulSet := func(name string) *appsv1.StatefulSet {
			return &appsv1.StatefulSet{ObjectMeta: objMeta(name, name), Spec: appsv1.StatefulSetSpec{
				Selector: selector, ServiceName: name,
				Template: corev1.PodTemplateSpec{
					ObjectMeta: metav1.ObjectMeta{Labels: selector.MatchLabels},
					Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: "c", Image: "img"}}},
				},
			}}
		}
		service := func(name string) *corev1.Service {
			return &corev1.Service{ObjectMeta: objMeta(name, name),
				Spec: corev1.ServiceSpec{Ports: []corev1.ServicePort{{Port: 8080}}}}
		}
		legacy := []client.Object{
			statefulSet("endpoint"), service("endpoint"), service("canyonos-endpoint"),
			&networkingv1.Ingress{ObjectMeta: objMeta("canyonos-endpoint", "canyonos-endpoint"),
				Spec: networkingv1.IngressSpec{DefaultBackend: &networkingv1.IngressBackend{
					Service: &networkingv1.IngressServiceBackend{
						Name: "canyonos-endpoint", Port: networkingv1.ServiceBackendPort{Number: 8080}},
				}}},
			&appsv1.Deployment{ObjectMeta: objMeta("canyonos-gc", "canyonos-gc"), Spec: appsv1.DeploymentSpec{
				Selector: selector, Template: statefulSet("x").Spec.Template,
			}},
			&corev1.ServiceAccount{ObjectMeta: objMeta("canyonos-gc", "canyonos-gc")},
			&rbacv1.Role{ObjectMeta: objMeta("canyonos-gc", "canyonos-gc")},
			&rbacv1.RoleBinding{ObjectMeta: objMeta("canyonos-gc", "canyonos-gc"),
				RoleRef: rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: "canyonos-gc"}},
			&corev1.Secret{ObjectMeta: objMeta("canyonos-api-key", "canyonos-api-key")},
			&corev1.Secret{ObjectMeta: objMeta("canyonos-redis", "canyonos-redis"),
				Data: map[string][]byte{builders.RedisPasswordKey(builders.RedisUserController): []byte("old")}},
			statefulSet("canyonos-redis"), service("canyonos-redis"),
			&networkingv1.NetworkPolicy{ObjectMeta: objMeta("canyonos-redis", "canyonos-redis")},
		}
		for _, obj := range legacy {
			Expect(controllerutil.SetControllerReference(project, obj, k8sClient.Scheme())).To(Succeed())
			Expect(k8sClient.Create(ctx, obj)).To(Succeed())
		}
		redisPod := &corev1.Pod{
			ObjectMeta: objMeta("canyonos-redis-0", builders.RedisComponent),
			Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: "redis", Image: "redis"}}},
		}
		Expect(k8sClient.Create(ctx, redisPod)).To(Succeed())
		disk := &corev1.PersistentVolumeClaim{
			ObjectMeta: objMeta("data-canyonos-redis-0", builders.RedisComponent),
			Spec: corev1.PersistentVolumeClaimSpec{
				AccessModes: []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
				Resources: corev1.VolumeResourceRequirements{
					Requests: corev1.ResourceList{corev1.ResourceStorage: resource.MustParse("1Gi")}},
			},
		}
		Expect(k8sClient.Create(ctx, disk)).To(Succeed())

		By("another project in the namespace leaves them alone: they are not its own")
		other := validProject("beta")
		other.Namespace = namespace
		other.Spec.ProjectID = "00000000-0000-4000-8000-000000000013"
		Expect(k8sClient.Create(ctx, other)).To(Succeed())
		_, err := reconciler().Reconcile(ctx, reconcile.Request{
			NamespacedName: types.NamespacedName{Namespace: namespace, Name: "beta"},
		})
		Expect(err).NotTo(HaveOccurred())
		for _, obj := range legacy {
			Expect(k8sClient.Get(ctx, client.ObjectKeyFromObject(obj), obj)).To(Succeed())
			Expect(obj.GetDeletionTimestamp()).To(BeNil())
		}

		By("its own project deletes them, keeping its Redis's disk")
		reconcileProject()
		for _, obj := range legacy {
			err := k8sClient.Get(ctx, client.ObjectKeyFromObject(obj), obj)
			if redis, ok := obj.(*appsv1.StatefulSet); ok && redis.Name == "canyonos-redis" {
				// Orphaned: envtest has no garbage collector to finish the deletion.
				Expect(err).NotTo(HaveOccurred())
				Expect(redis.DeletionTimestamp).NotTo(BeNil())
				Expect(redis.Finalizers).To(ContainElement(metav1.FinalizerOrphanDependents))
				continue
			}
			Expect(apierrors.IsNotFound(err)).To(BeTrue(), "%T %s", obj, obj.GetName())
		}
		err = k8sClient.Get(ctx, client.ObjectKeyFromObject(redisPod), redisPod)
		Expect(apierrors.IsNotFound(err)).To(BeTrue(), "the old Redis's pod")
		get(disk, disk.Name)

		By("its Redis of the new name mounts the old disk, which goes with the project")
		reconcileProject()
		redis := &appsv1.StatefulSet{}
		get(redis, builders.RedisName(testProjectName))
		Expect(redis.Spec.VolumeClaimTemplates).To(BeEmpty())
		Expect(builders.ClaimInUse(redis)).To(Equal("data-canyonos-redis-0"))
		get(disk, disk.Name)
		Expect(disk.OwnerReferences).To(ContainElement(HaveField("Name", testProjectName)))
		markReady(builders.RedisName(testProjectName))
		reconcileProject()
		get(&appsv1.StatefulSet{}, builders.EndpointWorkload(testProjectName))
		get(&appsv1.Deployment{}, builders.GCName(testProjectName))

		By("its Redis keeps mounting it on every later pass")
		reconcileProject()
		get(redis, builders.RedisName(testProjectName))
		Expect(builders.ClaimInUse(redis)).To(Equal("data-canyonos-redis-0"))
	})

	It("with --fixed-users=false, leaves the user IDs of every pod unset", func() {
		createProject(nil)
		platform := reconciler()
		platform.PlatformUsers = true
		reconcileOn := func() {
			_, err := platform.Reconcile(ctx, reconcile.Request{
				NamespacedName: types.NamespacedName{Namespace: namespace, Name: testProjectName},
			})
			Expect(err).NotTo(HaveOccurred())
		}
		reconcileOn()
		markRedisReady()
		reconcileOn()
		agents := &CanyonAgentReconciler{
			Client: k8sClient, Scheme: k8sClient.Scheme(), APIReader: k8sClient, PlatformUsers: true,
			RedisFor: func(context.Context, *canyonosv1alpha1.CanyonProject) (redis.Cmdable, error) { return rdb, nil },
		}
		agent := validAgent(testAgentName)
		agent.Namespace = namespace
		Expect(k8sClient.Create(ctx, agent)).To(Succeed())
		_, err := agents.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
		Expect(err).NotTo(HaveOccurred())
		build := &canyonosv1alpha1.CanyonBuild{
			ObjectMeta: metav1.ObjectMeta{Name: "acme-t1", Namespace: namespace},
			Spec: canyonosv1alpha1.CanyonBuildSpec{
				Project: testProjectName, Config: "config/workflow_config.yaml", Registry: testRegistry, Tag: "t1",
			},
		}
		Expect(k8sClient.Create(ctx, build)).To(Succeed())
		builds := &CanyonBuildReconciler{
			Client: k8sClient, Scheme: k8sClient.Scheme(), ControllerImage: testControllerImage,
			BuilderAddress: "tcp://buildkitd.canyonos-build.svc:1234", PlatformUsers: true,
		}
		_, err = builds.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(build)})
		Expect(err).NotTo(HaveOccurred())

		// Every Deployment, StatefulSet and Job in the namespace, so one added later is checked too.
		templates := map[string]corev1.PodTemplateSpec{}
		deployments := &appsv1.DeploymentList{}
		statefulSets := &appsv1.StatefulSetList{}
		jobs := &batchv1.JobList{}
		for _, list := range []client.ObjectList{deployments, statefulSets, jobs} {
			Expect(k8sClient.List(ctx, list, client.InNamespace(namespace))).To(Succeed())
		}
		for _, d := range deployments.Items {
			templates["Deployment/"+d.Name] = d.Spec.Template
		}
		for _, s := range statefulSets.Items {
			templates["StatefulSet/"+s.Name] = s.Spec.Template
		}
		for _, j := range jobs.Items {
			templates["Job/"+j.Name] = j.Spec.Template
		}
		Expect(templates).To(HaveKey("Deployment/" + builders.GCName(testProjectName)))
		Expect(templates).To(HaveKey("StatefulSet/" + builders.EndpointWorkload(testProjectName)))
		Expect(templates).To(HaveKey("StatefulSet/" + builders.RedisName(testProjectName)))
		Expect(templates).To(HaveKey("StatefulSet/" + testAgentName))
		Expect(templates).To(HaveKey("Job/acme-t1"))
		for kind, template := range templates {
			security := template.Spec.SecurityContext
			Expect(security.RunAsUser).To(BeNil(), kind)
			Expect(security.RunAsGroup).To(BeNil(), kind)
			Expect(security.FSGroup).To(BeNil(), kind)
			Expect(*security.RunAsNonRoot).To(BeTrue(), kind)
		}
	})

	It("uses a project's own controller image, for a registry mirror", func() {
		createProject(func(p *canyonosv1alpha1.CanyonProject) {
			p.Spec.ControllerImage = "mirror.example.internal/canyonos-core:1.2.3"
		})
		reconcileProject()
		markRedisReady()
		reconcileProject()

		deployment := &appsv1.Deployment{}
		get(deployment, builders.GCName(testProjectName))
		Expect(deployment.Spec.Template.Spec.Containers[0].Image).
			To(Equal("mirror.example.internal/canyonos-core:1.2.3"))
	})

	It("puts back a Service someone deleted", func() {
		createProject(nil)
		reconcileProject()
		service := &corev1.Service{}
		get(service, builders.RedisName(testProjectName))
		Expect(k8sClient.Delete(ctx, service)).To(Succeed())

		reconcileProject()
		get(&corev1.Service{}, builders.RedisName(testProjectName))
	})

	It("runs nothing for an external Redis and publishes its address", func() {
		createProject(func(p *canyonosv1alpha1.CanyonProject) {
			p.Spec.Redis.Mode = redisExternal
			p.Spec.Redis.Host = testExternalRedisHost
		})
		reconcileProject()

		err := k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: builders.RedisName(testProjectName)},
			&appsv1.StatefulSet{})
		Expect(client.IgnoreNotFound(err)).To(Succeed())
		Expect(err).To(HaveOccurred())

		project := &canyonosv1alpha1.CanyonProject{}
		get(project, testProjectName)
		Expect(project.Status.RedisAddress).To(Equal("redis.example.internal:6379"))
		Expect(meta.IsStatusConditionTrue(project.Status.Conditions, ConditionRedisReady)).To(BeTrue())
	})

	It("turns a write conflict into a quiet retry", func() {
		conflict := apierrors.NewConflict(
			schema.GroupResource{Group: "apps", Resource: "deployments"}, "canyonos-gc", nil)
		result, err := retryOnConflict(conflict)
		Expect(err).NotTo(HaveOccurred())
		Expect(result.RequeueAfter).To(BeNumerically(">", 0))

		_, err = retryOnConflict(apierrors.NewForbidden(
			schema.GroupResource{Resource: "secrets"}, "x", nil))
		Expect(err).To(HaveOccurred())
	})

	It("ignores a project that no longer exists", func() {
		_, err := reconciler().Reconcile(ctx, reconcile.Request{
			NamespacedName: types.NamespacedName{Namespace: namespace, Name: "gone"},
		})
		Expect(err).NotTo(HaveOccurred())
	})
})

// fakeRedisAdmin stands in for a project's Redis in a rotation: it records what the
// operator told it.
type fakeRedisAdmin struct {
	// accepted is each set of passwords Redis was told to accept, in order.
	accepted []builders.RedisPasswordsByUser
	// closedOlderThan is how old the connections it was told to close were, each time.
	closedOlderThan []time.Duration
	// closedUsers are the users it was told to close every connection of, in order.
	closedUsers []string
	// restarted has it accept other passwords than it was told last, as a Redis
	// restarted from an old redis.conf does, until it is told again.
	restarted bool
	// refuseGetUser has it refuse ACL GETUSER, as a Redis started from a redis.conf
	// older than the operator's grant does, until it is told the passwords again.
	refuseGetUser bool
	// checks counts the times it was asked which passwords it accepts.
	checks int
}

// redisError is an error Redis replies with.
type redisError string

func (e redisError) Error() string { return string(e) }
func (redisError) RedisError()     {}

func (f *fakeRedisAdmin) MatchPasswords(
	_ context.Context, _ *canyonosv1alpha1.CanyonProject, _ *corev1.Secret, accept builders.RedisPasswordsByUser,
) ([]string, error) {
	f.checks++
	if f.refuseGetUser {
		return nil, fmt.Errorf("the users of a project's Redis, as the operator: %w",
			redisError("NOPERM User operator has no permissions to run the 'acl|getuser' command"))
	}
	if !f.restarted {
		return nil, nil
	}
	f.restarted = false
	f.accepted = append(f.accepted, accept)
	return builders.RedisUsers, nil
}

func (f *fakeRedisAdmin) CloseConnections(
	_ context.Context, _ *canyonosv1alpha1.CanyonProject, _ *corev1.Secret, user string,
) error {
	f.closedUsers = append(f.closedUsers, user)
	return nil
}

func (f *fakeRedisAdmin) SetPasswords(
	_ context.Context, _ *canyonosv1alpha1.CanyonProject, _ *corev1.Secret, accept builders.RedisPasswordsByUser,
) error {
	f.accepted = append(f.accepted, accept)
	f.refuseGetUser = false
	return nil
}

func (f *fakeRedisAdmin) CloseConnectionsOlderThan(
	_ context.Context, _ *canyonosv1alpha1.CanyonProject, _ *corev1.Secret, age time.Duration,
) error {
	f.closedOlderThan = append(f.closedOlderThan, age)
	return nil
}
