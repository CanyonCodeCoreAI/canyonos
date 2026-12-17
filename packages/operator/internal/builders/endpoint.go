/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package builders

import (
	"slices"
	"strconv"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
)

const (
	// EndpointAgentName is the endpoint's agent name in replica records and
	// routing, as core names its replica spec (canyonos_core.endpoint.SERVICE_NAME).
	EndpointAgentName = "endpoint"
	// WorkloadComponent is the app.kubernetes.io/name label of the endpoint's
	// StatefulSet, headless Service and pod (EndpointWorkload): its replica is
	// <project>-endpoint-0.<project>-endpoint.<ns>.svc.
	WorkloadComponent = "endpoint"
	// endpointGrace is how long a stopping endpoint finishes the calls it routed: an
	// agent's default, as on Docker.
	endpointGrace = 180
	// endpointPreStop covers the time routing takes to drop a stopping endpoint pod.
	endpointPreStop = 5
)

// EndpointSelector selects the project's endpoint pod.
func EndpointSelector(p *canyonosv1alpha1.CanyonProject) map[string]string {
	return map[string]string{LabelName: WorkloadComponent, LabelProject: p.Name}
}

// EndpointHeadlessService gives the endpoint's pod its stable DNS name, the address
// the CanyonOS API sends calls to and replicas send each finished call's result back
// to. A replacement pod takes the same name, so results of calls it queued before a
// restart still arrive.
func EndpointHeadlessService(p *canyonosv1alpha1.CanyonProject) *corev1.Service {
	return &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{
			Name: EndpointWorkload(p.Name), Namespace: p.Namespace, Labels: ProjectLabels(p, WorkloadComponent),
		},
		Spec: corev1.ServiceSpec{
			ClusterIP:                corev1.ClusterIPNone,
			PublishNotReadyAddresses: true,
			Selector:                 EndpointSelector(p),
			Ports: []corev1.ServicePort{{
				Name: portGRPC, Port: AgentPort, TargetPort: intstr.FromInt32(AgentPort),
			}},
		},
	}
}

// EndpointStatefulSet runs the endpoint from the canyonos-core image, as Docker
// does (`python -m canyonos_core.endpoint`): a LocalController with no agent that
// routes the calls the CanyonOS API sends it. One replica, as on every target; no app
// image and no app Secret.
func EndpointStatefulSet(p *canyonosv1alpha1.CanyonProject, image string) *appsv1.StatefulSet {
	labels := ProjectLabels(p, WorkloadComponent)
	probe := func(path string, period, failures int32) *corev1.Probe {
		return &corev1.Probe{
			ProbeHandler: corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{
				Path: path, Port: intstr.FromInt32(HealthPort),
			}},
			PeriodSeconds: period, FailureThreshold: failures, TimeoutSeconds: 3,
		}
	}
	resources := corev1.ResourceRequirements{
		Requests: corev1.ResourceList{
			corev1.ResourceCPU:    resource.MustParse("250m"),
			corev1.ResourceMemory: resource.MustParse("256Mi"),
		},
		Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("1Gi")},
	}
	if p.Spec.Endpoint.Resources != nil {
		resources = *p.Spec.Endpoint.Resources
	}

	pod := corev1.PodSpec{
		AutomountServiceAccountToken:  new(false),
		ImagePullSecrets:              p.Spec.ImagePullSecrets,
		TerminationGracePeriodSeconds: new(int64(endpointGrace)),
		SecurityContext: &corev1.PodSecurityContext{
			RunAsNonRoot:   new(true),
			RunAsUser:      new(int64(GCUID)),
			RunAsGroup:     new(int64(0)),
			SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
		},
		Containers: []corev1.Container{{
			Name:    "endpoint",
			Image:   image,
			Command: []string{pythonCommand, "-m", "canyonos_core.endpoint"},
			Env:     endpointEnv(p),
			Ports: []corev1.ContainerPort{
				{Name: portGRPC, ContainerPort: AgentPort},
				{Name: portHealth, ContainerPort: HealthPort},
			},
			VolumeMounts:    []corev1.VolumeMount{{Name: volumeTmp, MountPath: tmpDir}},
			StartupProbe:    probe("/startupz", 5, 72),
			ReadinessProbe:  probe("/readyz", 5, 2),
			LivenessProbe:   probe("/livez", 10, 6),
			Lifecycle:       preStopPause(endpointPreStop),
			Resources:       resources,
			SecurityContext: restrictedContainer(),
		}},
		Volumes: []corev1.Volume{
			{Name: volumeTmp, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}},
		},
	}
	applyPlacement(&pod, p.Spec.Placement)
	quickEviction(&pod)

	return &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{Name: EndpointWorkload(p.Name), Namespace: p.Namespace, Labels: labels},
		Spec: appsv1.StatefulSetSpec{
			ServiceName: EndpointWorkload(p.Name),
			Replicas:    new(int32(1)),
			// The operator replaces its pod with a second one already serving (a surge
			// update), so an upgrade does not leave the workflow group without an endpoint.
			UpdateStrategy: appsv1.StatefulSetUpdateStrategy{Type: appsv1.OnDeleteStatefulSetStrategyType},
			Selector:       &metav1.LabelSelector{MatchLabels: EndpointSelector(p)},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: labels},
				Spec:       pod,
			},
		},
	}
}

// endpointEnv is what Docker gives the endpoint's container, with the pod's own
// address and the health and drain opt-ins. No LLM gateway variables: it runs no
// agent.
func endpointEnv(p *canyonosv1alpha1.CanyonProject) []corev1.EnvVar {
	return append([]corev1.EnvVar{
		{Name: "POD_NAME", ValueFrom: &corev1.EnvVarSource{
			FieldRef: &corev1.ObjectFieldSelector{FieldPath: "metadata.name"},
		}},
		{Name: "CANYONOS_AGENT_HOST", Value: "$(POD_NAME)." + EndpointWorkload(p.Name) + "." + p.Namespace + ".svc"},
		{Name: "CANYONOS_AGENT_PORT", Value: strconv.Itoa(AgentPort)},
		pollIntervalEnv(p),
		logsEnabledEnv(p),
		{Name: envHealthPort, Value: strconv.Itoa(HealthPort)},
		// As for an agent: the drain counts from the SIGTERM that follows the preStop pause.
		{Name: "CANYONOS_SHUTDOWN_GRACE_SECONDS", Value: strconv.Itoa(endpointGrace - endpointPreStop)},
		{Name: envHome, Value: tmpDir},
	}, slices.Concat(replicaIDEnv(EndpointAgentName), TLSEnv(p, EndpointTLSName(p.Name)), RedisEnv(p, RedisUserAgent))...)
}
