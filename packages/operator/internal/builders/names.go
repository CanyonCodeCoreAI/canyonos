/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package builders

import (
	"crypto/sha256"
	"encoding/hex"
	"regexp"
	"strings"
)

// MaxObjectName is the longest name ObjectName gives. A StatefulSet's pods carry the
// label controller-revision-hash, `<name>-<10 characters>`, which may be at most 63
// characters: a longer StatefulSet name gets no pods.
const MaxObjectName = 52

// objectNameHash is how many hex characters of the hash a shortened name ends with.
const objectNameHash = 8

// dnsLabel is a name a Service may have (an RFC 1035 label): a letter first, then
// letters, digits and hyphens, never a hyphen last.
var dnsLabel = regexp.MustCompile(`^[a-z]([-a-z0-9]*[a-z0-9])?$`)

// ObjectName is the name of one of project's objects, `<project>-<suffix>`
// (acme-canyonos-redis, acme-helloagent), so several projects share a namespace without
// sharing an object. suffix is what the object was called when a namespace ran one
// project: canyonos-redis, endpoint, an agent's ResourceName.
//
// When that is not a Service name of at most MaxObjectName characters (too long, a
// digit or a dot in the project's name), the name becomes
// `<project, shortened>-<hash>-<suffix>`, where hash is the first 8 hex characters of
// the sha256 of `<project>/<suffix>`, so two projects never shorten to the same name; it
// starts with "x" when the project's name does not start with a letter. A suffix too
// long to keep is shortened with the rest: `<project>-<suffix>`, cut, then `-<hash>`.
//
// Core mirrors it (canyonos_core/kubernetes/names.py, and the CLI's copy);
// testdata/object_names.json holds the cases both must agree on.
func ObjectName(project, suffix string) string {
	name := project + "-" + suffix
	if len(name) <= MaxObjectName && dnsLabel.MatchString(name) {
		return name
	}
	sum := sha256.Sum256([]byte(project + "/" + suffix))
	hash := hex.EncodeToString(sum[:])[:objectNameHash]
	head, tail := cleanName(project), cleanName(suffix)
	if head == "" || head[0] < 'a' || head[0] > 'z' {
		head = "x" + head
	}
	// The project, the hash and the suffix, each joined by a hyphen.
	room := MaxObjectName - len(tail) - objectNameHash - 2
	if tail != "" && room >= 1 {
		return strings.TrimRight(head[:min(room, len(head))], "-") + "-" + hash + "-" + tail
	}
	joined := head
	if tail != "" {
		joined += "-" + tail
	}
	keep := MaxObjectName - objectNameHash - 1
	return strings.TrimRight(joined[:min(keep, len(joined))], "-") + "-" + hash
}

// cleanName is name in lowercase with anything but letters, digits and hyphens made a
// hyphen, and no hyphen first or last.
func cleanName(name string) string {
	return strings.Trim(notDNS.ReplaceAllString(strings.ToLower(name), "-"), "-")
}

// The names a project's own objects had when a namespace ran one project, and keep
// after its name: ObjectName(project, legacy name).
const (
	endpointSuffix = "canyonos-endpoint"
	workloadSuffix = "endpoint"
	redisSuffix    = "canyonos-redis"
	gcSuffix       = "canyonos-gc"
	keyHashSuffix  = "canyonos-api-key"
	podsSuffix     = "canyonos-pods"
)

// EndpointName is what the project's endpoint HTTP Service and its Ingress were
// called before the CanyonOS API took the project's calls; the operator deletes those
// it left.
func EndpointName(p string) string { return ObjectName(p, endpointSuffix) }

// EndpointWorkload is the StatefulSet and headless Service project p's endpoint had
// (builders/endpoint.go).
func EndpointWorkload(p string) string { return ObjectName(p, workloadSuffix) }

// RedisName is the project's Redis: its StatefulSet, Service, NetworkPolicy and Secret.
func RedisName(p string) string { return ObjectName(p, redisSuffix) }

// GCName is the project's global controller: its Deployment, ServiceAccount, Role and
// RoleBinding.
func GCName(p string) string { return ObjectName(p, gcSuffix) }

// APIKeyName is the project's Secret with its API key's hash.
func APIKeyName(p string) string { return ObjectName(p, keyHashSuffix) }

// PodsPolicyName is the project's NetworkPolicy admitting its own pods to each other.
func PodsPolicyName(p string) string { return ObjectName(p, podsSuffix) }

// AgentName is the name of an agent's CanyonAgent, StatefulSet and headless Service in
// project p: ObjectName of its ResourceName.
func AgentName(p, agentName string) string { return ObjectName(p, ResourceName(agentName)) }
