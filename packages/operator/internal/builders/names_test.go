/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package builders

import (
	"encoding/json"
	"os"
	"strings"
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/util/validation"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
)

// The cases core's and the CLI's names.py are checked against too
// (bun run kubernetes-names:check), so all three name an object alike.
func TestObjectNameMatchesTheSharedCases(t *testing.T) {
	raw, err := os.ReadFile("testdata/object_names.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct{ Project, Suffix, Name string }
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	if len(fixture.Cases) == 0 {
		t.Fatal("no cases")
	}
	for _, c := range fixture.Cases {
		if got := ObjectName(c.Project, c.Suffix); got != c.Name {
			t.Errorf("ObjectName(%q, %q) = %q, want %q", c.Project, c.Suffix, got, c.Name)
		}
	}
}

func TestObjectNameIsAServiceNameAStatefulSetCanRun(t *testing.T) {
	projects := []string{
		"acme", "1st", "team.payments", "a",
		"a-project-name-far-longer-than-any-object-name-may-be-in-kubernetes-at-all",
		"0b6e2a1c-3d4f-4a5b-8c9d-0e1f2a3b4c5d",
	}
	suffixes := []string{
		endpointSuffix, workloadSuffix, redisSuffix, gcSuffix, keyHashSuffix, podsSuffix, "helloagent",
		"an-agent-whose-name-alone-is-longer-than-a-statefulset-name-may-be",
	}
	for _, project := range projects {
		for _, suffix := range suffixes {
			name := ObjectName(project, suffix)
			if len(name) > MaxObjectName {
				t.Errorf("ObjectName(%q, %q) = %q: %d characters", project, suffix, name, len(name))
			}
			if problems := validation.IsDNS1035Label(name); len(problems) > 0 {
				t.Errorf("ObjectName(%q, %q) = %q: %v", project, suffix, name, problems)
			}
		}
	}
}

func TestShortenedNamesOfTwoProjectsDiffer(t *testing.T) {
	// Alike in their first 43 characters, so only the hash tells them apart.
	a := "checkout-workflows-for-the-production-org-stage-alice"
	b := "checkout-workflows-for-the-production-org-stage-bob"
	for _, suffix := range []string{endpointSuffix, workloadSuffix, redisSuffix, gcSuffix, "helloagent"} {
		if ObjectName(a, suffix) == ObjectName(b, suffix) {
			t.Errorf("%s: both projects get %q", suffix, ObjectName(a, suffix))
		}
	}
}

// testAgent is an agent's name in its project's config.
const testAgent = "HelloAgent"

func testProject(name string) *canyonosv1alpha1.CanyonProject {
	return &canyonosv1alpha1.CanyonProject{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "org-a"}}
}

// Two projects in one namespace: no object name in common, and no selector of one
// matches a pod of the other.
func TestTwoProjectsShareNoNameOrPod(t *testing.T) {
	names := func(p *canyonosv1alpha1.CanyonProject) map[string]string {
		agent := &canyonosv1alpha1.CanyonAgent{
			ObjectMeta: metav1.ObjectMeta{Name: AgentName(p.Name, testAgent), Namespace: p.Namespace},
			Spec:       canyonosv1alpha1.CanyonAgentSpec{ProjectRef: p.Name, AgentName: testAgent},
		}
		return map[string]string{
			"Service/endpoint":          EndpointService(p).Name,
			"Service/endpoint-headless": EndpointHeadlessService(p).Name,
			"StatefulSet/endpoint":      EndpointStatefulSet(p, "core").Name,
			"Ingress/endpoint":          EndpointName(p.Name),
			"StatefulSet/redis":         RedisStatefulSet(p, RedisImage, "v1").Name,
			"Service/redis":             RedisService(p).Name,
			"Secret/redis":              RedisSecret(p, "pw").Name,
			"NetworkPolicy/redis":       RedisNetworkPolicy(p, "canyonos-system", "").Name,
			"NetworkPolicy/pods":        PodsNetworkPolicy(p, "canyonos-system", "", false).Name,
			"Deployment/gc":             GCDeployment(p, "core", "", "").Name,
			"ServiceAccount/gc":         GCServiceAccount(p).Name,
			"Role/gc":                   GCRole(p).Name,
			"RoleBinding/gc":            GCRoleBinding(p).Name,
			"Secret/api-key":            APIKeySecret(p).Name,
			"StatefulSet/agent":         AgentStatefulSet(p, agent).Name,
			"Service/agent":             AgentService(p, agent).Name,
		}
	}
	a, b := testProject("shop"), testProject("shop-stage-alice")
	namesA, namesB := names(a), names(b)
	for object, name := range namesA {
		if namesB[object] == name {
			t.Errorf("%s: both projects name it %q", object, name)
		}
	}
	// Within one project, two objects of the same kind never share a name either.
	seen := map[string]string{}
	for object, name := range namesA {
		kind, _, _ := strings.Cut(object, "/")
		if other, ok := seen[kind+"/"+name]; ok {
			t.Errorf("%s and %s are both %s %q", object, other, kind, name)
		}
		seen[kind+"/"+name] = object
	}

	agentB := &canyonosv1alpha1.CanyonAgent{
		ObjectMeta: metav1.ObjectMeta{Name: AgentName(b.Name, testAgent)},
		Spec:       canyonosv1alpha1.CanyonAgentSpec{ProjectRef: b.Name, AgentName: testAgent},
	}
	podsOfB := []labels.Set{
		EndpointStatefulSet(b, "core").Spec.Template.Labels,
		RedisStatefulSet(b, RedisImage, "v1").Spec.Template.Labels,
		GCDeployment(b, "core", "", "").Spec.Template.Labels,
		AgentStatefulSet(b, agentB).Spec.Template.Labels,
	}
	agentA := &canyonosv1alpha1.CanyonAgent{
		ObjectMeta: metav1.ObjectMeta{Name: AgentName(a.Name, testAgent)},
		Spec:       canyonosv1alpha1.CanyonAgentSpec{ProjectRef: a.Name, AgentName: testAgent},
	}
	selectorsOfA := map[string]map[string]string{
		"endpoint": EndpointSelector(a), "redis": RedisSelector(a), "gc": GCSelector(a), "agent": AgentSelector(agentA),
	}
	for name, selector := range selectorsOfA {
		if _, ok := selector[LabelProject]; !ok {
			t.Errorf("the %s selector has no project label", name)
		}
		for _, pod := range podsOfB {
			if labels.SelectorFromSet(selector).Matches(pod) {
				t.Errorf("project %s's %s selector matches a pod of project %s: %v", a.Name, name, b.Name, pod)
			}
		}
	}
	policy := PodsNetworkPolicy(a, "canyonos-system", "", true)
	selector, err := metav1.LabelSelectorAsSelector(&policy.Spec.PodSelector)
	if err != nil {
		t.Fatal(err)
	}
	for _, pod := range podsOfB {
		if selector.Matches(pod) {
			t.Errorf("project %s's pods policy selects a pod of project %s", a.Name, b.Name)
		}
	}
	for _, peer := range policy.Spec.Ingress[0].From {
		if peer.PodSelector != nil && peer.NamespaceSelector == nil {
			for _, pod := range podsOfB {
				if labels.SelectorFromSet(peer.PodSelector.MatchLabels).Matches(pod) {
					t.Errorf("project %s's pods policy admits a pod of project %s", a.Name, b.Name)
				}
			}
		}
	}
}

// The endpoint's pod is left to the namespace's other policies until one isolates it.
func TestPodsPolicySelectsTheEndpointOnlyWhenIsolated(t *testing.T) {
	p := testProject("shop")
	endpoint := labels.Set(EndpointStatefulSet(p, "core").Spec.Template.Labels)
	redis := labels.Set(RedisStatefulSet(p, RedisImage, "v1").Spec.Template.Labels)
	for _, isolated := range []bool{false, true} {
		policy := PodsNetworkPolicy(p, "canyonos-system", "canyonos-dashboard", isolated)
		selector, err := metav1.LabelSelectorAsSelector(&policy.Spec.PodSelector)
		if err != nil {
			t.Fatal(err)
		}
		if selector.Matches(endpoint) != isolated {
			t.Errorf("isolated=%t: selects the endpoint: %t", isolated, selector.Matches(endpoint))
		}
		if !selector.Matches(redis) {
			t.Errorf("isolated=%t: does not select Redis", isolated)
		}
		if got := len(policy.Spec.Ingress[0].From); got != 3 {
			t.Errorf("admits %d peers, want the project, the operator and the dashboard's API", got)
		}
	}
}

func TestEndpointURLIsTheProjectsService(t *testing.T) {
	p := testProject("shop")
	if got, want := EndpointServiceURL(p), "http://shop-canyonos-endpoint.org-a.svc:8080"; got != want {
		t.Errorf("EndpointServiceURL = %q, want %q", got, want)
	}
	if got, want := RedisAddress(p), "shop-canyonos-redis.org-a.svc:6379"; got != want {
		t.Errorf("RedisAddress = %q, want %q", got, want)
	}
}
