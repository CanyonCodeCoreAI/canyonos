/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package builders

import (
	"encoding/json"
	"fmt"
	"strconv"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
)

const (
	// EndpointComponent is the app.kubernetes.io/name label of the endpoint's Service
	// and Ingress, which callers reach it at (EndpointName).
	EndpointComponent = "canyonos-endpoint"
	// EndpointPort is where the endpoint serves HTTP inside the cluster.
	EndpointPort = 8080
	// EndpointAgentName is the endpoint's agent name in replica records and
	// routing, as core names its replica spec (canyonos_core.endpoint.SERVICE_NAME).
	EndpointAgentName = "endpoint"
	// WorkloadComponent is the app.kubernetes.io/name label of the endpoint's
	// StatefulSet, headless Service and pod (EndpointWorkload): its replica is
	// <project>-endpoint-0.<project>-endpoint.<ns>.svc.
	WorkloadComponent = "endpoint"
	// endpointGrace is how long a stopping endpoint finishes its HTTP requests (its
	// gunicorn allows 30 s) and the calls it forwarded: an agent's default, as on Docker.
	endpointGrace = 180
	// endpointPreStop covers the time a Service's endpoints and an ingress controller
	// take to drop a stopping endpoint pod.
	endpointPreStop = 5
)

// EndpointServiceURL is the endpoint's address inside the cluster, published while
// it has no Route or Ingress.
func EndpointServiceURL(p *canyonosv1alpha1.CanyonProject) string {
	return fmt.Sprintf("http://%s.%s.svc:%d", EndpointName(p.Name), p.Namespace, EndpointPort)
}

// EndpointURL is where callers reach the endpoint, published in the project's status
// and by the global controller: the URL the project gives, else its Ingress host
// (https with a certificate, its own or the ingress controller's), else the
// in-cluster Service.
func EndpointURL(p *canyonosv1alpha1.CanyonProject) string {
	endpoint := p.Spec.Endpoint
	switch {
	case endpoint.URL != "":
		return endpoint.URL
	case endpoint.Ingress == nil:
		return EndpointServiceURL(p)
	case endpoint.Ingress.TLSSecretName != "" || endpoint.Ingress.TLS:
		return "https://" + endpoint.Ingress.Host
	default:
		return "http://" + endpoint.Ingress.Host
	}
}

// EndpointIngress exposes the endpoint's Service at the project's host, through the
// ingress class it names (or the cluster's default). The ingress controller, its
// load balancer, DNS and certificates stay the customer's.
func EndpointIngress(p *canyonosv1alpha1.CanyonProject) *networkingv1.Ingress {
	spec := p.Spec.Endpoint.Ingress
	ingress := &networkingv1.Ingress{
		ObjectMeta: metav1.ObjectMeta{
			Name: EndpointName(p.Name), Namespace: p.Namespace,
			Labels: ProjectLabels(p, EndpointComponent), Annotations: spec.Annotations,
		},
		Spec: networkingv1.IngressSpec{
			IngressClassName: spec.ClassName,
			Rules: []networkingv1.IngressRule{{
				Host: spec.Host,
				IngressRuleValue: networkingv1.IngressRuleValue{HTTP: &networkingv1.HTTPIngressRuleValue{
					Paths: []networkingv1.HTTPIngressPath{{
						Path:     "/",
						PathType: new(networkingv1.PathTypePrefix),
						Backend: networkingv1.IngressBackend{Service: &networkingv1.IngressServiceBackend{
							Name: EndpointName(p.Name), Port: networkingv1.ServiceBackendPort{Number: EndpointPort},
						}},
					}},
				}},
			}},
		},
	}
	switch {
	case spec.TLSSecretName != "":
		ingress.Spec.TLS = []networkingv1.IngressTLS{{Hosts: []string{spec.Host}, SecretName: spec.TLSSecretName}}
	case spec.TLS:
		// The controller's own certificate: an empty entry, which OpenShift makes an
		// edge Route with its router's certificate (a host listed without a Secret it
		// takes for a missing Secret, and makes no Route).
		ingress.Spec.TLS = []networkingv1.IngressTLS{{}}
	}
	return ingress
}

// EndpointSelector selects the project's endpoint pod.
func EndpointSelector(p *canyonosv1alpha1.CanyonProject) map[string]string {
	return map[string]string{LabelName: WorkloadComponent, LabelProject: p.Name}
}

// EndpointService is where callers reach the endpoint's HTTP API, by a name that
// stays the same whichever pod serves it.
func EndpointService(p *canyonosv1alpha1.CanyonProject) *corev1.Service {
	return &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{
			Name: EndpointName(p.Name), Namespace: p.Namespace, Labels: ProjectLabels(p, EndpointComponent),
		},
		Spec: corev1.ServiceSpec{
			Selector: EndpointSelector(p),
			Ports: []corev1.ServicePort{{
				Name: "http", Port: EndpointPort, TargetPort: intstr.FromInt32(EndpointPort),
			}},
		},
	}
}

// EndpointHeadlessService gives the endpoint's pod its stable DNS name, the address
// replicas send each finished call's result back to. A replacement pod takes the
// same name, so results of calls it queued before a restart still arrive.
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
// does (`python -m canyonos_core.endpoint`): gunicorn serving the agent method on
// 8080, beside a LocalController with no agent that routes its calls. One replica,
// as on every target; no app image and no app Secret.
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
				{Name: "http", ContainerPort: EndpointPort},
				{Name: portGRPC, ContainerPort: AgentPort},
				{Name: portHealth, ContainerPort: HealthPort},
			},
			// gunicorn keeps its worker heartbeats in /tmp.
			VolumeMounts:   []corev1.VolumeMount{{Name: volumeTmp, MountPath: tmpDir}},
			StartupProbe:   probe("/startupz", 5, 72),
			ReadinessProbe: probe("/readyz", 5, 2),
			LivenessProbe:  probe("/livez", 10, 6),
			// Keep serving HTTP until the Service and ingress stop sending here.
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
			// update), so an upgrade does not leave callers without an endpoint.
			UpdateStrategy: appsv1.StatefulSetUpdateStrategy{Type: appsv1.OnDeleteStatefulSetStrategyType},
			Selector:       &metav1.LabelSelector{MatchLabels: EndpointSelector(p)},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: labels},
				Spec:       pod,
			},
		},
	}
}

// endpointRoute is one route as the endpoint reads it from CANYONOS_ENDPOINT_ROUTES
// (canyonos_core/endpoint), with core's field names: workflow_id, not workflowID.
type endpointRoute struct {
	Workflow   string   `json:"workflow"`
	WorkflowID string   `json:"workflow_id,omitempty"`
	Agent      string   `json:"agent"`
	Method     string   `json:"method"`
	Arguments  []string `json:"arguments,omitempty"`
}

// endpointRoutes is the project's routes as the endpoint reads them.
func endpointRoutes(p *canyonosv1alpha1.CanyonProject) string {
	routes := make([]endpointRoute, 0, len(p.Spec.Endpoint.Routes))
	for _, route := range p.Spec.Endpoint.Routes {
		routes = append(routes, endpointRoute{
			Workflow: route.Workflow, WorkflowID: route.WorkflowID,
			Agent: route.Agent, Method: route.Method, Arguments: route.Arguments,
		})
	}
	encoded, _ := json.Marshal(routes)
	return string(encoded)
}

// endpointEnv is what Docker gives the endpoint's container, with the pod's own
// address and the health and drain opt-ins. No LLM gateway variables: it runs no
// agent.
func endpointEnv(p *canyonosv1alpha1.CanyonProject) []corev1.EnvVar {
	routes := endpointRoutes(p)
	return append([]corev1.EnvVar{
		{Name: "POD_NAME", ValueFrom: &corev1.EnvVarSource{
			FieldRef: &corev1.ObjectFieldSelector{FieldPath: "metadata.name"},
		}},
		{Name: "CANYONOS_AGENT_HOST", Value: "$(POD_NAME)." + EndpointWorkload(p.Name) + "." + p.Namespace + ".svc"},
		{Name: "CANYONOS_AGENT_PORT", Value: strconv.Itoa(AgentPort)},
		{Name: "CANYONOS_ENDPOINT_ROUTES", Value: routes},
		pollIntervalEnv(p),
		logsEnabledEnv(p),
		{Name: envHealthPort, Value: strconv.Itoa(HealthPort)},
		// As for an agent: the drain counts from the SIGTERM that follows the preStop pause.
		{Name: "CANYONOS_SHUTDOWN_GRACE_SECONDS", Value: strconv.Itoa(endpointGrace - endpointPreStop)},
		{Name: envHome, Value: tmpDir},
		// Empty: the endpoint has no dashboard database to look a finished request up
		// in. Docker's default is the dashboard's container name, which doesn't resolve
		// here, and the dashboard's Postgres admits only its own API anyway.
		{Name: "CANYONOS_DASHBOARD_DATABASE_URL", Value: ""},
	}, append(replicaIDEnv(EndpointAgentName), RedisEnv(p)...)...)
}
