/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

// Package redisstate is the Redis data CanyonOS's Python side reads about replicas:
// each ready replica's record, the replica sets, the desired counts and the routing
// table. Its format is core's replica contract
// (packages/core/canyonos_core/controller/replica_contract.json), which the
// controller's envtest suites and the kind E2E check it against.
package redisstate

import (
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
)

const (
	// Provider names a Kubernetes replica in its record.
	Provider = "kubernetes"
	// ReplicaPort is where every replica's LocalController serves gRPC.
	ReplicaPort = 50051

	AgentsKey    = "routing_table:agents"
	AddressesKey = "routing_table:addresses"
	StatefulKey  = "routing_table:stateful"
	UpKey        = "routing_table:up"
	// ReplicasKey lists every replica that still exists, stopping ones too: a call
	// handed to a replica not listed there fails as gone (core's local controller).
	ReplicasKey = "routing_table:replicas"
)

// Replica is one ready pod of an agent.
type Replica struct {
	AgentName    string // the agent's name in the config (HelloAgent)
	ResourceName string // its Kubernetes name (helloagent)
	Index        int
	PodName      string
	PodUID       string
	Namespace    string
	RedisHost    string
	RedisPort    int
	CreatedAt    string // seconds since the epoch, as Python's str(float)
}

// ReplicaID is a replica's ID, as core names it: its agent and the first 8 hex digits
// of its UID, here its pod's (HelloAgent-3f2a9c1e). The pod builds the same ID from the
// CANYONOS_REPLICA_AGENT and CANYONOS_REPLICA_UID it is given (core's
// controller/utils/replica_identity.py), so a replaced pod gets a new one. Core's
// replica contract gives example IDs that both are checked against
// (replica_id.examples), so change them with either.
func ReplicaID(agentName, uid string) string {
	hex := strings.ToLower(strings.ReplaceAll(uid, "-", ""))
	return agentName + "-" + hex[:min(8, len(hex))]
}

// ReplicaKey is a replica's record: agent_instance:HelloAgent-3f2a9c1e.
func ReplicaKey(agentName, uid string) string {
	return "agent_instance:" + ReplicaID(agentName, uid)
}

// ReplicaSetKey is an agent's set of replica IDs.
func ReplicaSetKey(agentName string) string {
	return "agent:" + agentName + ":instances"
}

// DesiredReplicasKey is the count the global controller scales from.
func DesiredReplicasKey(agentName string) string {
	return "agent:" + agentName + ":desired_replicas"
}

// StatusKey is where a replica reports its status, by its address.
func StatusKey(address string) string {
	return "controller:" + address + ":status"
}

// ControllerKeys are every key a replica writes about itself, by its address: its
// status, metrics and drain flag (core's local_controller.py).
func ControllerKeys(address string) []string {
	return []string{
		StatusKey(address),
		"controller:" + address + ":metrics",
		"controller:" + address + ":draining",
	}
}

// host is a replica's pod's stable DNS name, the pod's CANYONOS_AGENT_HOST.
func (r Replica) host() string {
	return fmt.Sprintf("%s.%s.%s.svc", r.PodName, r.ResourceName, r.Namespace)
}

// Address is where a replica takes calls: its host and gRPC port, the same string as
// the pod's CANYONOS_AGENT_HOST:CANYONOS_AGENT_PORT.
func (r Replica) Address() string {
	return fmt.Sprintf("%s:%d", r.host(), ReplicaPort)
}

// Record is the replica's record, in the fields the Docker and EC2 provisioner
// writes. Its container is its pod.
func (r Replica) Record() map[string]string {
	host := r.host()
	return map[string]string{
		"agent_name":        r.AgentName,
		"provider":          Provider,
		"replica_id":        ReplicaID(r.AgentName, r.PodUID),
		"replica_uid":       r.PodUID,
		"private_host":      host,
		"public_host":       host,
		"host_port":         strconv.Itoa(ReplicaPort),
		"container_port":    strconv.Itoa(ReplicaPort),
		"published_address": r.Address(),
		"address":           r.Address(),
		"redis_host":        r.RedisHost,
		"redis_port":        strconv.Itoa(r.RedisPort),
		"container_name":    r.PodName,
		"created_at":        r.CreatedAt,
	}
}

// AddressesJSON is an agent's entry in the routing table, byte for byte what
// Python's json.dumps writes: a list with ", " between items.
func AddressesJSON(addresses []string) string {
	quoted := make([]string, len(addresses))
	for i, address := range addresses {
		encoded, _ := json.Marshal(address) // a DNS name: ASCII, nothing to escape
		quoted[i] = string(encoded)
	}
	return "[" + strings.Join(quoted, ", ") + "]"
}
