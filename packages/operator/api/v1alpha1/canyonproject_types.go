/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package v1alpha1

import (
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
)

// RedisSpec says which Redis the project's replicas and global controller share.
// +kubebuilder:validation:XValidation:rule="!has(self.mode) || self.mode != \"external\" || (has(self.host) && size(self.host) > 0)",message="an external Redis needs a host"
type RedisSpec struct {
	// mode is internal (the operator runs Redis in the project's namespace) or
	// external (a Redis the cluster already has, such as ElastiCache).
	// +kubebuilder:validation:Enum=internal;external
	// +kubebuilder:default=internal
	// +optional
	Mode string `json:"mode,omitempty"`

	// storage is the size of an internal Redis's disk.
	// +kubebuilder:default="1Gi"
	// +optional
	Storage *resource.Quantity `json:"storage,omitempty"`

	// storageClassName picks the disk type of an internal Redis; empty uses the
	// cluster's default class.
	// +optional
	StorageClassName *string `json:"storageClassName,omitempty"`

	// host of an external Redis.
	// +optional
	Host string `json:"host,omitempty"`

	// port of an external Redis.
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=65535
	// +kubebuilder:default=6379
	// +optional
	Port int32 `json:"port,omitempty"`

	// tls connects to an external Redis over TLS.
	// +optional
	TLS bool `json:"tls,omitempty"`

	// passwordSecretRef names a Secret in the namespace whose `password` key
	// (and optional `username` key) logs in to an external Redis. An internal
	// Redis always gets a password the operator generates.
	// +optional
	PasswordSecretRef string `json:"passwordSecretRef,omitempty"`
}

// EndpointSpec is the agent methods the project's workflows are called at, through
// the CanyonOS API, and its endpoint's pod: the runtime that routes those calls.
type EndpointSpec struct {
	// routes are the agent methods the project's workflows are called at.
	// +kubebuilder:validation:MinItems=1
	// +required
	Routes []EndpointRoute `json:"routes"`

	// resources of the endpoint's pod; by default it requests 250m CPU and 256Mi
	// and may use up to 1Gi of memory.
	// +optional
	Resources *corev1.ResourceRequirements `json:"resources,omitempty"`
}

// EndpointRoute is one agent method a workflow is called at.
type EndpointRoute struct {
	// workflow is the workflow the agent belongs to.
	// +kubebuilder:validation:MinLength=1
	// +required
	Workflow string `json:"workflow"`

	// workflowID is the workflow's own ID: the CanyonOS API takes its calls at
	// POST /<workflowID>. A workflow group from before workflow IDs gives none. A UUID
	// in either case, as the CanyonOS API takes an upload's.
	// +kubebuilder:validation:Pattern=`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`
	// +optional
	WorkflowID string `json:"workflowID,omitempty"`

	// agent is the name of the agent whose method the route calls, as in the
	// workflow's config (for example Workflow).
	// +kubebuilder:validation:MinLength=1
	// +required
	Agent string `json:"agent"`

	// method is the agent function the route calls.
	// +kubebuilder:validation:MinLength=1
	// +required
	Method string `json:"method"`

	// arguments are the method's argument names; a request without one of them is
	// refused.
	// +listType=atomic
	// +optional
	Arguments []string `json:"arguments,omitempty"`
}

// Placement says where the project's own pods (Redis, global controller,
// endpoint) may run. Agents carry their own placement.
type Placement struct {
	// +optional
	NodeSelector map[string]string `json:"nodeSelector,omitempty"`
	// +optional
	Tolerations []corev1.Toleration `json:"tolerations,omitempty"`
	// +optional
	Affinity *corev1.Affinity `json:"affinity,omitempty"`
}

// AuthSpec is who may call the project's workflows: the one API key the CanyonOS API
// accepts for them, as `Authorization: Bearer <key>`.
type AuthSpec struct {
	// apiKeyHash is the sha256 of the API key, as 64 lowercase hex characters: the key
	// `canyonos deploy --api-key` saved on the deploying machine. Empty or absent, the
	// CanyonOS API takes the project's calls from anyone.
	// +kubebuilder:validation:Pattern=`^[0-9a-f]{64}$`
	// +optional
	APIKeyHash string `json:"apiKeyHash,omitempty"`
}

// CanyonProjectSpec is one CanyonOS project. Several may share a namespace: each of its
// objects is named after the project (`<project>-canyonos-redis`) and labelled
// canyonos.canyoncode.ai/project=<project>.
type CanyonProjectSpec struct {
	// projectID names the project in telemetry and the dashboard. The CLI writes
	// it into the project's config once; it never changes.
	// +kubebuilder:validation:Pattern=`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="projectID cannot change"
	// +required
	ProjectID string `json:"projectID"`

	// displayName is the name the dashboard shows.
	// +optional
	DisplayName string `json:"displayName,omitempty"`

	// configRef names the ConfigMap holding the project's config/*.yaml files.
	// +kubebuilder:validation:MinLength=1
	// +required
	ConfigRef string `json:"configRef"`

	// envSecretRef names the Secret holding the deployment's environment (API keys
	// from the .env beside its deployment.yaml), given to the global controller.
	// +optional
	EnvSecretRef string `json:"envSecretRef,omitempty"`

	// endpoint is the agent methods the project's workflows are called at.
	// +required
	Endpoint EndpointSpec `json:"endpoint"`

	// redis is the Redis the project's replicas and global controller share.
	// +kubebuilder:default={}
	// +optional
	Redis RedisSpec `json:"redis,omitzero"`

	// controllerImage overrides the canyonos-core image (global controller,
	// endpoint, builds), for a registry mirror; by default the operator uses the
	// image matching its own version.
	// +optional
	ControllerImage string `json:"controllerImage,omitempty"`

	// imagePullSecrets pull the project's images from a private registry.
	// +optional
	ImagePullSecrets []corev1.LocalObjectReference `json:"imagePullSecrets,omitempty"`

	// agentServiceAccountName runs the agents as an existing ServiceAccount, for
	// cloud credentials such as EKS Pod Identity. Empty: a ServiceAccount with no
	// Kubernetes API access.
	// +optional
	AgentServiceAccountName string `json:"agentServiceAccountName,omitempty"`

	// placement says where the project's own pods may run.
	// +optional
	Placement *Placement `json:"placement,omitempty"`

	// pollIntervalSeconds is how often replicas report and the global controller
	// polls (the config's poll_interval).
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=3600
	// +kubebuilder:default=5
	// +optional
	PollIntervalSeconds int32 `json:"pollIntervalSeconds,omitempty"`

	// logs streams failure and log detail into each future (the config's logs).
	// +kubebuilder:default=true
	// +optional
	Logs *bool `json:"logs,omitempty"`

	// auth is the API key the project's workflows are called with.
	// +optional
	Auth *AuthSpec `json:"auth,omitempty"`
}

// RedisPasswordRotationState is how far a Redis password rotation got.
// +kubebuilder:validation:Enum=Rotating;Stalled;Rotated;Refused;Failed
type RedisPasswordRotationState string

const (
	// RedisPasswordRotating: Redis accepts the new passwords beside the old ones
	// while the project's pods move to the new ones.
	RedisPasswordRotating RedisPasswordRotationState = "Rotating"
	// RedisPasswordStalled: a pod that would move has no node to run on.
	RedisPasswordStalled RedisPasswordRotationState = "Stalled"
	// RedisPasswordRotated: the old passwords no longer work.
	RedisPasswordRotated RedisPasswordRotationState = "Rotated"
	// RedisPasswordRefused: the operator does not rotate this Redis's passwords (an
	// external Redis, or a Redis Secret CanyonOS did not make).
	RedisPasswordRefused RedisPasswordRotationState = "Refused"
	// RedisPasswordFailed: the last step failed; the operator tries it again.
	RedisPasswordFailed RedisPasswordRotationState = "Failed"
)

// RedisPasswordRotationStatus reports one Redis password rotation.
type RedisPasswordRotationStatus struct {
	// request is the rotate-redis-password annotation value this reports on.
	Request string `json:"request"`

	// state is how far the operator got with it.
	State RedisPasswordRotationState `json:"state"`

	// message says more, empty when there is nothing to add.
	// +optional
	Message string `json:"message,omitempty"`
}

// CanyonProjectStatus is what the operator last observed of the project.
type CanyonProjectStatus struct {
	// conditions: Ready, RedisReady, ControllerReady, EndpointReady, and
	// RedisPasswordRotated once a rotation was asked for.
	// +listType=map
	// +listMapKey=type
	// +optional
	Conditions []metav1.Condition `json:"conditions,omitempty"`

	// redisAddress is host:port of the project's Redis.
	// +optional
	RedisAddress string `json:"redisAddress,omitempty"`

	// redisPasswordRotation is how far the last Redis password rotation asked for
	// (the canyonos.canyoncode.ai/rotate-redis-password annotation) got; unset
	// until one is asked for.
	// +optional
	RedisPasswordRotation *RedisPasswordRotationStatus `json:"redisPasswordRotation,omitempty"`

	// observedGeneration is the spec generation the status describes.
	// +optional
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:resource:shortName=cproj
// +kubebuilder:printcolumn:name="Project ID",type=string,JSONPath=`.spec.projectID`
// +kubebuilder:printcolumn:name="Ready",type=string,JSONPath=`.status.conditions[?(@.type=="Ready")].status`
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=`.metadata.creationTimestamp`

// CanyonProject is one CanyonOS project: its Redis, global controller and endpoint.
type CanyonProject struct {
	metav1.TypeMeta `json:",inline"`

	// metadata is a standard object metadata
	// +optional
	metav1.ObjectMeta `json:"metadata,omitzero"`

	// spec defines the desired state of CanyonProject
	// +required
	Spec CanyonProjectSpec `json:"spec"`

	// status defines the observed state of CanyonProject
	// +optional
	Status CanyonProjectStatus `json:"status,omitzero"`
}

// +kubebuilder:object:root=true

// CanyonProjectList contains a list of CanyonProject
type CanyonProjectList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitzero"`
	Items           []CanyonProject `json:"items"`
}

func init() {
	SchemeBuilder.Register(func(s *runtime.Scheme) error {
		s.AddKnownTypes(SchemeGroupVersion, &CanyonProject{}, &CanyonProjectList{})
		return nil
	})
}
