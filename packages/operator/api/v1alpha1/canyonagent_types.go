/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package v1alpha1

import (
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
)

// CanyonAgentSpec is one agent of a project, built from its code: its own image,
// with a LocalController.
type CanyonAgentSpec struct {
	// projectRef names the CanyonProject, in this namespace, the agent belongs to.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="projectRef cannot change"
	// +required
	ProjectRef string `json:"projectRef"`

	// agentName is the agent's name in the project's config (HelloAgent);
	// requests are routed by it. The object's own name is its project's name and its
	// DNS form (acme-helloagent); one named by its DNS form alone (helloagent), as
	// before projects shared a namespace, still runs until one of the new name does.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="agentName cannot change"
	// +required
	AgentName string `json:"agentName"`

	// type is database on a CanyonAgent that an operator before database agents were
	// removed ran as a stock database image; the operator leaves such an agent and its
	// StatefulSet, Service and disk as they are until a deploy without it deletes it.
	// Nothing sets it now.
	// +kubebuilder:validation:Enum=agent;database
	// +optional
	Type string `json:"type,omitempty"`

	// image runs the agent; agent images are named by digest, so an unchanged
	// agent keeps its pods.
	// +kubebuilder:validation:MinLength=1
	// +required
	Image string `json:"image"`

	// replicas is how many pods run the agent. The CLI sets it from the config and
	// the global controller changes it through /scale; nothing else writes it.
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:default=1
	// +optional
	Replicas *int32 `json:"replicas,omitempty"`

	// stateful keeps each conversation on one replica (sticky routing).
	// +optional
	Stateful bool `json:"stateful,omitempty"`

	// resources are the agent's CPU and memory requests and limits.
	// +optional
	Resources corev1.ResourceRequirements `json:"resources,omitempty"`

	// env adds environment variables to the agent.
	// +optional
	Env []corev1.EnvVar `json:"env,omitempty"`

	// envSecretRef names the Secret holding the agent's project's .env (its API keys), given to its pods.
	// +optional
	EnvSecretRef string `json:"envSecretRef,omitempty"`

	// hostedAgents are the agents this agent also runs with `deploy_mode: toy`; calls to them are routed to its replicas.
	// +optional
	HostedAgents []string `json:"hostedAgents,omitempty"`

	// terminationGracePeriodSeconds is how long a stopping replica may finish the
	// calls it accepted before it is killed.
	// +kubebuilder:validation:Minimum=20
	// +kubebuilder:validation:Maximum=3600
	// +kubebuilder:default=180
	// +optional
	TerminationGracePeriodSeconds *int64 `json:"terminationGracePeriodSeconds,omitempty"`

	// database is the storage of such a database agent, kept as it was and unread.
	// +kubebuilder:pruning:PreserveUnknownFields
	// +optional
	Database *runtime.RawExtension `json:"database,omitempty"`

	// placement says where the agent's pods may run.
	// +optional
	Placement *Placement `json:"placement,omitempty"`
}

// CanyonAgentStatus is what the operator last observed of the agent.
type CanyonAgentStatus struct {
	// replicas is how many pods exist; /scale reads it.
	// +optional
	Replicas int32 `json:"replicas,omitempty"`

	// readyReplicas is how many pods are ready.
	// +optional
	ReadyReplicas int32 `json:"readyReplicas,omitempty"`

	// selector selects the agent's pods, for /scale.
	// +optional
	Selector string `json:"selector,omitempty"`

	// endpoints are the replicas requests are routed to (host:port).
	// +listType=atomic
	// +optional
	Endpoints []string `json:"endpoints,omitempty"`

	// conditions: Ready, Routed.
	// +listType=map
	// +listMapKey=type
	// +optional
	Conditions []metav1.Condition `json:"conditions,omitempty"`

	// observedGeneration is the spec generation the status describes.
	// +optional
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:subresource:scale:specpath=.spec.replicas,statuspath=.status.replicas,selectorpath=.status.selector
// +kubebuilder:resource:shortName=cagent
// +kubebuilder:printcolumn:name="Agent",type=string,JSONPath=`.spec.agentName`
// +kubebuilder:printcolumn:name="Desired",type=integer,JSONPath=`.spec.replicas`
// +kubebuilder:printcolumn:name="Ready",type=integer,JSONPath=`.status.readyReplicas`
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=`.metadata.creationTimestamp`

// CanyonAgent is one agent of a CanyonOS project, run as a StatefulSet.
type CanyonAgent struct {
	metav1.TypeMeta `json:",inline"`

	// metadata is a standard object metadata
	// +optional
	metav1.ObjectMeta `json:"metadata,omitzero"`

	// spec defines the desired state of CanyonAgent
	// +required
	Spec CanyonAgentSpec `json:"spec"`

	// status defines the observed state of CanyonAgent
	// +optional
	Status CanyonAgentStatus `json:"status,omitzero"`
}

// +kubebuilder:object:root=true

// CanyonAgentList contains a list of CanyonAgent
type CanyonAgentList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitzero"`
	Items           []CanyonAgent `json:"items"`
}

func init() {
	SchemeBuilder.Register(func(s *runtime.Scheme) error {
		s.AddKnownTypes(SchemeGroupVersion, &CanyonAgent{}, &CanyonAgentList{})
		return nil
	})
}
