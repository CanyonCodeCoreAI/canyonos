/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package builders

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"slices"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
)

const (
	// RedisComponent is the app.kubernetes.io/name label of the project's Redis
	// objects and pod, named RedisName.
	RedisComponent = "canyonos-redis"
	// RedisPort is canyonos_shared's DEFAULT_REDIS_PORT, which `bun run copied-values:check`
	// checks it against.
	RedisPort      = 6379
	RedisImage     = "redis:7.4-alpine"
	RedisConfigKey = "redis.conf"
	// ExternalRedisPasswordKey and ExternalRedisUsernameKey (optional) hold the login
	// to an external Redis in the customer's Secret (spec.redis.passwordSecretRef).
	ExternalRedisPasswordKey = "password"
	ExternalRedisUsernameKey = "username"
	// RedisModeExternal is a project on a Redis the cluster already has, not the operator's.
	RedisModeExternal = "external"
	// ConfigHashAnnotation on Redis's pod template is its Secret's UID, so a new
	// Secret (the old one deleted: an emergency rotation) restarts Redis. A rotation
	// updates the Secret in place and changes Redis's passwords live instead.
	ConfigHashAnnotation = "canyonos.canyoncode.ai/config-hash"
	// RedisLoginAnnotation on the pod template of every pod that signs in to the
	// project's Redis names the password it uses (RedisPasswordID, or an external
	// Redis Secret's SecretVersion): their environment holds the password, so a new
	// one must restart them too.
	RedisLoginAnnotation = "canyonos.canyoncode.ai/redis-login"
	// RedisSettingsAnnotation on Redis's pod template names its redis.conf without the
	// passwords (RedisSettingsVersion). Redis reads redis.conf only when it starts, so
	// new settings or permissions, such as a new operator's, restart it once. A
	// rotation changes only the passwords, so it restarts nothing.
	RedisSettingsAnnotation = "canyonos.canyoncode.ai/redis-settings"
	// RedisMaxMemory is Redis's own memory limit: 60% of its container's limit
	// (redisMemoryLimit). The rest is headroom for the copy Redis makes when it
	// rewrites its AOF. At this limit Redis refuses writes and never evicts a key. The
	// Global Controller frees memory well before that (core's
	// controller/utils/redis_memory.py). Docker gives its Redis the same limit
	// (core's controller/utils/redis_container.py).
	RedisMaxMemory   = "300mb"
	redisMemoryLimit = "512Mi"

	redisUID       = 999     // the redis image's own user
	redisContainer = "redis" // container and port name
	// redisProbePassword is what the probes send as the probe user's password, which
	// it does not have: redis-cli signs in only with one.
	redisProbePassword = "unused"

	volumeConfig = "config"
	volumeData   = "data"
	// tmpDir is HOME and scratch space for non-root CanyonOS processes.
	tmpDir        = "/tmp"
	redisDataPath = "/data"
	redisConfPath = "/etc/redis"
)

// RedisAddress is where the project's pods reach its internal Redis, independent
// of the cluster's DNS domain.
func RedisAddress(p *canyonosv1alpha1.CanyonProject) string {
	return fmt.Sprintf("%s.%s.svc:%d", RedisName(p.Name), p.Namespace, RedisPort)
}

// RedisHostPort is the Redis the project's pods use, internal or external.
func RedisHostPort(p *canyonosv1alpha1.CanyonProject) (string, int32) {
	if p.Spec.Redis.Mode == RedisModeExternal {
		return p.Spec.Redis.Host, p.Spec.Redis.Port
	}
	return fmt.Sprintf("%s.%s.svc", RedisName(p.Name), p.Namespace), RedisPort
}

// RedisSelector selects the project's Redis pod.
func RedisSelector(p *canyonosv1alpha1.CanyonProject) map[string]string {
	return map[string]string{LabelName: RedisComponent, LabelProject: p.Name}
}

// redisSettings are redis.conf's lines after its users: AOF on its disk; a memory
// limit of RedisMaxMemory with noeviction, since futures and routing must never be
// dropped to make room; and TLS alone on its port, taking only clients with a
// certificate the project's CA signed (RedisTLSName's, mounted at redisTLSPath).
var redisSettings = fmt.Sprintf(
	"appendonly yes\ndir %s\nmaxmemory %s\nmaxmemory-policy noeviction\n"+
		"port 0\ntls-port %d\ntls-cert-file %s\ntls-key-file %s\ntls-ca-cert-file %s\n"+
		"tls-auth-clients yes\n",
	redisDataPath, RedisMaxMemory, RedisPort,
	redisTLSPath+"/"+TLSCertKey, redisTLSPath+"/"+TLSKeyKey, redisTLSPath+"/"+TLSCAKey,
)

// RedisSettingsVersion names redis.conf without its passwords: its users' permissions
// and redisSettings (RedisSettingsAnnotation). It is the first 16 hex characters of
// their SHA-256, and tells nothing about a password.
func RedisSettingsVersion() string {
	sum := sha256.Sum256([]byte(RedisConfig(RedisPasswordsByUser{})))
	return hex.EncodeToString(sum[:8])
}

// RedisDefaultUser is the default user's line: off, so no client can sign in as it, but
// allowed every command and key. Redis replays the append-only file as the default user
// and checks each transaction's commands against its rules: a default user with no
// rights drops every MULTI/EXEC block on a restart, the operator's replica records and
// routing table included. Core's redis_users.DEFAULT_USER is the same line.
const RedisDefaultUser = "user default reset off ~* &* +@all"

// RedisConfig is redis.conf: the users and their passwords come from this file,
// never a command line (two passwords a user while a rotation moves pods to the new
// one), and the default user is off, so every client signs in as its own; then
// redisSettings.
func RedisConfig(accepted RedisPasswordsByUser) string {
	users := make([]string, 0, 2+len(RedisUsers))
	users = append(users,
		RedisDefaultUser,
		"user "+redisUserProbe+" reset on nopass -@all +ping",
	)
	for _, user := range RedisUsers {
		users = append(users, "user "+strings.Join(RedisUserRule(user, accepted[user]...), " "))
	}
	return strings.Join(users, "\n") + "\n" + redisSettings
}

// SecretVersion names one version of a Secret: a new Secret or any change to it
// gets a new one. Taken from its metadata, never its contents: an annotation is
// readable by anyone who may view the workload, and a hash of a password would let
// them test guesses offline.
func SecretVersion(secret *corev1.Secret) string {
	return string(secret.UID) + "." + secret.ResourceVersion
}

// StampRedisLogin marks a pod template with the name of the Redis password its pods
// use (RedisLoginAnnotation); nothing when login is empty.
func StampRedisLogin(template *corev1.PodTemplateSpec, login string) {
	if login == "" {
		return
	}
	if template.Annotations == nil {
		template.Annotations = map[string]string{}
	}
	template.Annotations[RedisLoginAnnotation] = login
}

// RedisSecret holds each user's generated password (for clients, as
// RedisPasswordKey(user); together named by `passwordID`) and the redis.conf that
// sets them.
func RedisSecret(p *canyonosv1alpha1.CanyonProject, passwords map[string]string, passwordID string) *corev1.Secret {
	secret := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name:        RedisName(p.Name),
			Namespace:   p.Namespace,
			Labels:      ProjectLabels(p, RedisComponent),
			Annotations: map[string]string{RedisPasswordIDAnnotation: passwordID},
		},
		Type: corev1.SecretTypeOpaque,
		Data: map[string][]byte{},
	}
	for _, user := range RedisUsers {
		secret.Data[RedisPasswordKey(user)] = []byte(passwords[user])
	}
	secret.Data[RedisConfigKey] = []byte(RedisConfig(RedisAccepted(secret)))
	return secret
}

// RedisStatefulSet runs one Redis pod with its data on a persistent volume, under
// the restricted Pod Security profile.
func RedisStatefulSet(p *canyonosv1alpha1.CanyonProject, image, secretUID string) *appsv1.StatefulSet {
	labels := ProjectLabels(p, RedisComponent)
	// Redis takes only TLS with a client certificate: the probes present its own, and
	// sign in as the probe user, which needs no password.
	ping := &corev1.ExecAction{Command: []string{
		"redis-cli", "--tls", "--user", redisUserProbe,
		"--cacert", redisTLSPath + "/" + TLSCAKey,
		"--cert", redisTLSPath + "/" + TLSCertKey,
		"--key", redisTLSPath + "/" + TLSKeyKey,
		"ping",
	}}

	volumeClaim := corev1.PersistentVolumeClaim{
		ObjectMeta: metav1.ObjectMeta{Name: volumeData, Labels: labels},
		Spec: corev1.PersistentVolumeClaimSpec{
			AccessModes:      []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
			StorageClassName: p.Spec.Redis.StorageClassName,
			Resources: corev1.VolumeResourceRequirements{
				Requests: corev1.ResourceList{corev1.ResourceStorage: redisStorage(p)},
			},
		},
	}

	pod := corev1.PodSpec{
		AutomountServiceAccountToken: new(false),
		ImagePullSecrets:             p.Spec.ImagePullSecrets,
		SecurityContext: &corev1.PodSecurityContext{
			RunAsNonRoot:   new(true),
			RunAsUser:      new(int64(redisUID)),
			RunAsGroup:     new(int64(redisUID)),
			FSGroup:        new(int64(redisUID)),
			SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
		},
		Containers: []corev1.Container{{
			Name:  redisContainer,
			Image: image,
			Args:  []string{"redis-server", redisConfPath + "/" + RedisConfigKey},
			Ports: []corev1.ContainerPort{{Name: redisContainer, ContainerPort: RedisPort}},
			Env:   []corev1.EnvVar{{Name: "REDISCLI_AUTH", Value: redisProbePassword}},
			VolumeMounts: []corev1.VolumeMount{
				{Name: volumeData, MountPath: redisDataPath},
				{Name: volumeConfig, MountPath: redisConfPath, ReadOnly: true},
				{Name: volumeTLS, MountPath: redisTLSPath, ReadOnly: true},
			},
			ReadinessProbe: &corev1.Probe{ProbeHandler: corev1.ProbeHandler{Exec: ping}, PeriodSeconds: 5},
			LivenessProbe: &corev1.Probe{
				ProbeHandler: corev1.ProbeHandler{Exec: ping}, PeriodSeconds: 10, FailureThreshold: 6,
			},
			Resources: corev1.ResourceRequirements{
				Requests: corev1.ResourceList{
					corev1.ResourceCPU:    resource.MustParse("100m"),
					corev1.ResourceMemory: resource.MustParse("128Mi"),
				},
				Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse(redisMemoryLimit)},
			},
			SecurityContext: restrictedContainer(),
		}},
		Volumes: []corev1.Volume{
			{Name: volumeConfig, VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{
				SecretName: RedisName(p.Name),
				Items:      []corev1.KeyToPath{{Key: RedisConfigKey, Path: RedisConfigKey}},
			}}},
			// Readable by Redis's group (the pod's fsGroup), not by everyone.
			{Name: volumeTLS, VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{
				SecretName: RedisTLSName(p.Name), DefaultMode: new(int32(0o440)),
			}}},
		},
	}
	applyPlacement(&pod, p.Spec.Placement)

	return &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{Name: RedisName(p.Name), Namespace: p.Namespace, Labels: labels},
		Spec: appsv1.StatefulSetSpec{
			ServiceName: RedisName(p.Name),
			Replicas:    new(int32(1)),
			Selector:    &metav1.LabelSelector{MatchLabels: RedisSelector(p)},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{
					Labels: labels,
					Annotations: map[string]string{
						ConfigHashAnnotation:    secretUID,
						RedisSettingsAnnotation: RedisSettingsVersion(),
					},
				},
				Spec: pod,
			},
			VolumeClaimTemplates: []corev1.PersistentVolumeClaim{volumeClaim},
			// Redis's disk goes with the project; Kubernetes otherwise keeps it forever.
			PersistentVolumeClaimRetentionPolicy: &appsv1.StatefulSetPersistentVolumeClaimRetentionPolicy{
				WhenDeleted: appsv1.DeletePersistentVolumeClaimRetentionPolicyType,
				WhenScaled:  appsv1.RetainPersistentVolumeClaimRetentionPolicyType,
			},
		},
	}
}

// RedisService is the project's stable address for its Redis.
func RedisService(p *canyonosv1alpha1.CanyonProject) *corev1.Service {
	return &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{
			Name: RedisName(p.Name), Namespace: p.Namespace, Labels: ProjectLabels(p, RedisComponent),
		},
		Spec: corev1.ServiceSpec{
			Selector: RedisSelector(p),
			Ports: []corev1.ServicePort{{
				Name: redisContainer, Port: RedisPort, TargetPort: intstr.FromString(redisContainer),
			}},
		},
	}
}

// RedisNetworkPolicy admits only the project's own pods, the operator, and the
// cluster's CanyonOS API (when there is one) to its Redis.
func RedisNetworkPolicy(
	p *canyonosv1alpha1.CanyonProject, operatorNamespace, apiNamespace string,
) *networkingv1.NetworkPolicy {
	peers := []networkingv1.NetworkPolicyPeer{
		{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{LabelProject: p.Name}}},
		namespacePeer(operatorNamespace),
	}
	if apiNamespace != "" {
		peers = append(peers, apiPeer(apiNamespace))
	}
	return &networkingv1.NetworkPolicy{
		ObjectMeta: metav1.ObjectMeta{
			Name: RedisName(p.Name), Namespace: p.Namespace, Labels: ProjectLabels(p, RedisComponent),
		},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{MatchLabels: RedisSelector(p)},
			PolicyTypes: []networkingv1.PolicyType{networkingv1.PolicyTypeIngress},
			Ingress: []networkingv1.NetworkPolicyIngressRule{{
				From: peers,
				Ports: []networkingv1.NetworkPolicyPort{{
					Protocol: new(corev1.ProtocolTCP),
					Port:     new(intstr.FromInt32(RedisPort)),
				}},
			}},
		},
	}
}

func redisStorage(p *canyonosv1alpha1.CanyonProject) resource.Quantity {
	if p.Spec.Redis.Storage != nil {
		return *p.Spec.Redis.Storage
	}
	return resource.MustParse("1Gi")
}

func namespacePeer(namespace string) networkingv1.NetworkPolicyPeer {
	return networkingv1.NetworkPolicyPeer{NamespaceSelector: &metav1.LabelSelector{
		MatchLabels: map[string]string{"kubernetes.io/metadata.name": namespace},
	}}
}

// restrictedContainer meets the restricted Pod Security profile.
func restrictedContainer() *corev1.SecurityContext {
	return &corev1.SecurityContext{
		AllowPrivilegeEscalation: new(false),
		ReadOnlyRootFilesystem:   new(true),
		Capabilities:             &corev1.Capabilities{Drop: []corev1.Capability{dropAll}},
	}
}

// evictionSeconds is how long a stateless CanyonOS pod stays on a node that stopped
// answering before Kubernetes evicts it (its default is 300 s).
const evictionSeconds = 30

// quickEviction lets a stateless pod (agents, the endpoint, the global controller)
// leave a lost node after 30 s instead of five minutes, unless the project's
// placement already says how long it tolerates that.
func quickEviction(pod *corev1.PodSpec) {
	for _, key := range []string{corev1.TaintNodeNotReady, corev1.TaintNodeUnreachable} {
		if slices.ContainsFunc(pod.Tolerations, func(t corev1.Toleration) bool { return t.Key == key }) {
			continue
		}
		pod.Tolerations = append(pod.Tolerations, corev1.Toleration{
			Key: key, Operator: corev1.TolerationOpExists, Effect: corev1.TaintEffectNoExecute,
			TolerationSeconds: new(int64(evictionSeconds)),
		})
	}
}

func applyPlacement(pod *corev1.PodSpec, placement *canyonosv1alpha1.Placement) {
	if placement == nil {
		return
	}
	pod.NodeSelector = placement.NodeSelector
	pod.Tolerations = placement.Tolerations
	pod.Affinity = placement.Affinity
}
