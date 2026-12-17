/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package builders

import (
	"crypto/sha256"
	"encoding/hex"
	"slices"
	"time"

	corev1 "k8s.io/api/core/v1"
)

// The users of a project's internal Redis: one per kind of client, each with its own
// password and only the access it needs. None may run admin or dangerous commands
// (FLUSHALL, CONFIG, KEYS, INFO, ...); the operator alone may change passwords and
// close connections, for a rotation.
//
// The Docker target gives its Redis the same users and permissions
// (packages/core/canyonos_core/controller/utils/redis_users.py): keep them in step.
const (
	// RedisUserController is the Global Controller's: every key.
	RedisUserController = "controller"
	// RedisUserAgent is the agents' and the endpoint's, where the customer's code
	// runs: it reads every key but writes only requests' keys (futures, requests,
	// affinity, executions, delivered telemetry) and replicas' status and metrics,
	// and publishes only request events. Routing, governance, budget settings,
	// scaling and replica records stay out of its reach; a request's own budget
	// (`request:<id>:max_cost`, `:cost`, ...) does not, since the LLM gateway and the
	// Local Controller in the agent's container write it with this user.
	RedisUserAgent = "agent"
	// RedisUserDashboard is the cluster dashboard's API, which takes workflow calls
	// and edits budgets, governance, prompts and scaling: every key.
	RedisUserDashboard = "dashboard"
	// RedisUserOperator is this operator's: replica records and routing, and the
	// passwords themselves.
	RedisUserOperator = "operator"
	// redisUserProbe is Redis's own probes': PING alone, with no password, so a
	// rotation never fails them (their environment is fixed when Redis starts).
	// Signing in still takes a certificate the project's CA signed.
	redisUserProbe = "probe"
)

// The Redis Secret's annotations, and the one that asks for a rotation.
const (
	// RedisPasswordIDAnnotation on the Redis Secret names its current passwords (a
	// random id, never derived from them), so pods restart when they change and not
	// on the Secret's other updates.
	RedisPasswordIDAnnotation = "canyonos.canyoncode.ai/redis-password-id"
	// RotateRedisPasswordAnnotation on a CanyonProject asks for new Redis passwords:
	// any new value (`canyonos rotate-redis-password` writes the time) starts one
	// rotation.
	RotateRedisPasswordAnnotation = "canyonos.canyoncode.ai/rotate-redis-password"
	// RotationRequestAnnotation on the Redis Secret is the RotateRedisPasswordAnnotation
	// value of its last rotation; RotationStartedAnnotation, while one runs, when it
	// began.
	RotationRequestAnnotation = "canyonos.canyoncode.ai/rotation-request"
	RotationStartedAnnotation = "canyonos.canyoncode.ai/rotation-started"
)

// RedisUsers are the users with a password, in the order redis.conf lists them.
var RedisUsers = []string{RedisUserController, RedisUserAgent, RedisUserDashboard, RedisUserOperator}

// redisCommands is every command but admin and dangerous ones (FLUSHALL, CONFIG,
// KEYS, INFO, ...), which no CanyonOS process runs.
var redisCommands = []string{"+@all", "-@admin", "-@dangerous"}

// redisPermissions is what each user may do, in ACL SETUSER's terms. The agent's keys
// are the ones canyonos_core writes from a replica (local_controller.py,
// local_controller_frontend.py, otel_writer.py). They include each request's budget
// and every replica's status, so the customer's code can change them: see AGENT in
// canyonos_core's redis_users.py, which this must match.
var redisPermissions = map[string][]string{
	RedisUserController: slices.Concat([]string{"~*", "&*"}, redisCommands),
	RedisUserAgent: slices.Concat([]string{
		"%R~*", "~future:*", "~request:*", "~affinity:*", "~execute:*", "~telemetry:delivered:*",
		"~controller:*:status", "~controller:*:metrics", "resetchannels", "&request:events",
	}, redisCommands),
	RedisUserDashboard: slices.Concat([]string{"~*", "&*"}, redisCommands),
	RedisUserOperator: slices.Concat([]string{"~*", "&*"}, redisCommands,
		[]string{"+acl|setuser", "+acl|getuser", "+client|kill"}),
}

// RedisPasswordKey is the key of `user`'s password in the Redis Secret.
func RedisPasswordKey(user string) string { return user + "-password" }

// RedisPreviousPasswordKey holds the password of `user` a rotation replaces, while
// pods still use it; Redis accepts both until none does.
func RedisPreviousPasswordKey(user string) string { return user + "-previous-password" }

// RedisPasswordsByUser are the passwords Redis accepts, per user.
type RedisPasswordsByUser map[string][]string

// RedisAccepted is what the Redis Secret says Redis accepts: each user's password,
// after its previous one while a rotation runs.
func RedisAccepted(secret *corev1.Secret) RedisPasswordsByUser {
	accepted := RedisPasswordsByUser{}
	for _, user := range RedisUsers {
		for _, key := range []string{RedisPreviousPasswordKey(user), RedisPasswordKey(user)} {
			if password := string(secret.Data[key]); password != "" {
				accepted[user] = append(accepted[user], password)
			}
		}
	}
	return accepted
}

// RedisCurrent is each user's current password in the Redis Secret.
func RedisCurrent(secret *corev1.Secret) map[string]string {
	current := map[string]string{}
	for _, user := range RedisUsers {
		if password := string(secret.Data[RedisPasswordKey(user)]); password != "" {
			current[user] = password
		}
	}
	return current
}

// RedisRotating is a Redis Secret in the middle of a rotation: it still holds a
// previous password.
func RedisRotating(secret *corev1.Secret) bool {
	for _, user := range RedisUsers {
		if len(secret.Data[RedisPreviousPasswordKey(user)]) > 0 {
			return true
		}
	}
	return false
}

// RedisPasswordID names the current passwords of the Redis Secret
// (RedisPasswordIDAnnotation).
func RedisPasswordID(secret *corev1.Secret) string {
	return secret.Annotations[RedisPasswordIDAnnotation]
}

// RedisUserRule is `user` with exactly these passwords and its permissions, as ACL
// SETUSER's arguments (reset first, so it says everything the user may do); after
// "user", a line of redis.conf. Redis keeps only each password's SHA-256. A user with
// no password cannot sign in.
func RedisUserRule(user string, passwords ...string) []string {
	rule := []string{user, "reset", "on"}
	for _, hash := range RedisPasswordHashes(passwords...) {
		rule = append(rule, "#"+hash)
	}
	return append(rule, redisPermissions[user]...)
}

// RedisPasswordHashes are the SHA-256 hashes, in hex, Redis keeps of these passwords
// (ACL GETUSER lists them so), the empty ones left out.
func RedisPasswordHashes(passwords ...string) []string {
	hashes := []string{}
	for _, password := range passwords {
		if password == "" {
			continue
		}
		sum := sha256.Sum256([]byte(password))
		hashes = append(hashes, hex.EncodeToString(sum[:]))
	}
	return hashes
}

// BeginRedisRotation makes `next` each user's password in the Redis Secret, with the
// one it replaces kept as its previous password, and its redis.conf accept both:
// rotation `request`, started at `now`, its new passwords named `passwordID`.
func BeginRedisRotation(secret *corev1.Secret, next map[string]string, passwordID, request string, now time.Time) {
	current := RedisCurrent(secret)
	for _, user := range RedisUsers {
		secret.Data[RedisPasswordKey(user)] = []byte(next[user])
		if current[user] != "" {
			secret.Data[RedisPreviousPasswordKey(user)] = []byte(current[user])
		}
	}
	secret.Data[RedisConfigKey] = []byte(RedisConfig(RedisAccepted(secret)))
	if secret.Annotations == nil {
		secret.Annotations = map[string]string{}
	}
	secret.Annotations[RedisPasswordIDAnnotation] = passwordID
	secret.Annotations[RotationRequestAnnotation] = request
	secret.Annotations[RotationStartedAnnotation] = now.UTC().Format(time.RFC3339)
}

// EndRedisRotation drops the previous passwords from the Redis Secret, and its
// redis.conf accepts the current ones alone.
func EndRedisRotation(secret *corev1.Secret) {
	for _, user := range RedisUsers {
		delete(secret.Data, RedisPreviousPasswordKey(user))
	}
	secret.Data[RedisConfigKey] = []byte(RedisConfig(RedisAccepted(secret)))
	delete(secret.Annotations, RotationStartedAnnotation)
}

// RedisRotationStarted is when the Redis Secret's running rotation began.
func RedisRotationStarted(secret *corev1.Secret) (time.Time, error) {
	return time.Parse(time.RFC3339, secret.Annotations[RotationStartedAnnotation])
}
