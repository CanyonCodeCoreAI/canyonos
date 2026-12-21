/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package controller

import (
	"context"
	"fmt"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
	"github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/internal/builders"
)

// A rotation gives every user of a project's internal Redis (builders.RedisUsers) a
// new password with no downtime:
//
//  1. Redis accepts each user's new password beside the old one, live (nothing
//     restarts);
//  2. the Secret's `<user>-password` become the new ones, so every pod that signs in
//     to Redis restarts on them (their redis-login changes), a few at a time, while
//     the ones still on an old password keep working;
//  3. once none is left on one, Redis accepts only the new passwords and closes the
//     connections made before the rotation began, and the CanyonOS API's.
//
// Between rotations the operator checks that Redis accepts the Secret's passwords
// alone: one that restarted from a redis.conf its pod had not refreshed yet would take
// the old ones back.
//
// The Secret records where it is (`<user>-previous-password` while it runs), so the
// operator picks it up again after a restart.

const (
	// ConditionRedisPasswordRotated reports the last rotation asked for, as
	// status.redisPasswordRotation does: its reason is that rotation's state. A
	// project that never asked for one has none.
	ConditionRedisPasswordRotated = "RedisPasswordRotated"
	// rotationGrace keeps the old password valid at least this long when the
	// cluster has a CanyonOS API: it learns a new one from the project list this
	// operator writes (each minute) through its mounted Secret (refreshed within
	// about a minute).
	rotationGrace = 3 * time.Minute
	// rotationRecheck is how often a running rotation is looked at again.
	rotationRecheck = 10 * time.Second
	// redisPasswordsRecheck is how often, at most, the operator checks that a ready
	// Redis accepts its Secret's passwords alone. A Redis that was not ready is checked
	// as soon as it is ready again.
	redisPasswordsRecheck = time.Minute
)

// rotateRedisPassword moves a rotation the project asked for one step on, and says
// when to look again (0: nothing running). `redis` is the project's Redis Secret (nil
// for an external Redis). A step that fails is reported and tried again; the project
// keeps running on the passwords Redis accepts.
func (r *CanyonProjectReconciler) rotateRedisPassword(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, redis *corev1.Secret, redisReady bool,
) time.Duration {
	asked := project.Annotations[builders.RotateRedisPasswordAnnotation]
	if project.Spec.Redis.Mode == redisExternal {
		if asked != "" {
			setRotation(project, asked, canyonosv1alpha1.RedisPasswordRefused,
				"an external Redis's password is changed in its own Secret (spec.redis.passwordSecretRef)")
		}
		return 0
	}
	// No Secret yet: the project's Redis waits for an earlier release's disk to move
	// over (reconcileRedis). Nothing can rotate until it exists.
	if redis == nil {
		return 0
	}
	rotating := builders.RedisRotating(redis)
	if !rotating && (asked == "" || asked == redis.Annotations[builders.RotationRequestAnnotation]) {
		reportEnded(project, asked)
		return r.keepRedisPasswords(ctx, project, redis, redisReady)
	}
	if !redisReady || r.RedisAdmin == nil {
		return 0
	}
	if !metav1.IsControlledBy(redis, project) {
		setRotation(project, asked, canyonosv1alpha1.RedisPasswordRefused, fmt.Sprintf(
			"Secret %s is not CanyonOS's: only a password CanyonOS made is rotated", redis.Name))
		return 0
	}
	request, step := asked, r.startRotation
	if rotating {
		request, step = redis.Annotations[builders.RotationRequestAnnotation], r.finishRotation
	}
	next, err := step(ctx, project, redis, request)
	if err != nil {
		logf.FromContext(ctx).Error(err, "rotating the Redis passwords", "request", request)
		setRotation(project, request, canyonosv1alpha1.RedisPasswordFailed, err.Error())
		return rotationRecheck
	}
	return next
}

// startRotation gives each user a new password, accepted beside its current one, and
// makes the new ones those pods use.
func (r *CanyonProjectReconciler) startRotation(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, redis *corev1.Secret, request string,
) (time.Duration, error) {
	next, id, err := newRedisPasswords()
	if err != nil {
		return 0, err
	}
	started := redis.DeepCopy()
	builders.BeginRedisRotation(started, next, id, request, time.Now())
	// First Redis, then the Secret: a pod given a new password must get in. Should
	// the update below fail, the next attempt sets its own new passwords instead.
	if err := r.RedisAdmin.SetPasswords(ctx, project, redis, builders.RedisAccepted(started)); err != nil {
		return 0, err
	}
	if err := r.Update(ctx, started); err != nil {
		return 0, err
	}
	*redis = *started
	logf.FromContext(ctx).Info("rotating the Redis passwords: Redis accepts the new ones beside the old",
		"request", request)
	setRotation(project, request, canyonosv1alpha1.RedisPasswordRotating,
		"Redis accepts the new passwords; the project's pods move to them")
	return rotationRecheck, nil
}

// finishRotation retires the old passwords once no pod uses them (and the CanyonOS
// API has had time to learn the new ones).
func (r *CanyonProjectReconciler) finishRotation(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, redis *corev1.Secret, request string,
) (time.Duration, error) {
	// Both, again: a Redis restarted from a redis.conf its pod had not refreshed yet
	// would otherwise refuse one of them.
	if err := r.RedisAdmin.SetPasswords(ctx, project, redis, builders.RedisAccepted(redis)); err != nil {
		return 0, err
	}
	old, problem, err := r.podsOnOldPassword(ctx, project, builders.RedisPasswordID(redis))
	if err != nil {
		return 0, err
	}
	if old > 0 {
		state, message := canyonosv1alpha1.RedisPasswordRotating, fmt.Sprintf("%d pod(s) still use an old password", old)
		if problem != "" {
			state, message = canyonosv1alpha1.RedisPasswordStalled, message+": "+problem
		}
		setRotation(project, request, state, message)
		return rotationRecheck, nil
	}
	started, err := builders.RedisRotationStarted(redis)
	if err != nil {
		return 0, fmt.Errorf("when the rotation started, in Secret %s: %w", redis.Name, err)
	}
	if r.APINamespace != "" {
		if wait := time.Until(started.Add(rotationGrace)); wait > 0 {
			setRotation(project, request, canyonosv1alpha1.RedisPasswordRotating,
				"every pod uses the new passwords; the old ones stay valid until the CanyonOS API has the new one")
			return min(wait, rotationRecheck), nil
		}
	}

	ended := redis.DeepCopy()
	builders.EndRedisRotation(ended)
	if err := r.RedisAdmin.SetPasswords(ctx, project, redis, builders.RedisAccepted(ended)); err != nil {
		return 0, err
	}
	// Then close every connection made before the rotation began: signed in with an
	// old password, which a leak may have given someone else. The project's pods all
	// started since; a client older than that signs in again with a new password.
	// A second's margin keeps those that began right after.
	if err := r.RedisAdmin.CloseConnectionsOlderThan(ctx, project, redis, time.Since(started)-time.Second); err != nil {
		return 0, err
	}
	// And every connection of the CanyonOS API, which signed in with its old password until
	// it had the new one, since the rotation began too. It signs in again with the new.
	if err := r.RedisAdmin.CloseConnections(ctx, project, redis, builders.RedisUserDashboard); err != nil {
		return 0, err
	}
	if err := r.Update(ctx, ended); err != nil {
		return 0, err
	}
	*redis = *ended
	logf.FromContext(ctx).Info("rotated the Redis passwords: the old ones no longer work", "request", request)
	setRotation(project, request, canyonosv1alpha1.RedisPasswordRotated, "the old passwords no longer work")
	return 0, nil
}

// keepRedisPasswords has the project's Redis accept the passwords in `redis`, its
// Secret, alone again when it accepts others: right after a rotation ended, a Redis
// that restarted before its pod saw the new redis.conf took the old ones back. It
// checks at most once per redisPasswordsRecheck, and again once a Redis that was not
// ready is. Says when to look again (0: on the next reconcile).
func (r *CanyonProjectReconciler) keepRedisPasswords(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, redis *corev1.Secret, redisReady bool,
) time.Duration {
	key := client.ObjectKeyFromObject(project)
	if !redisReady {
		// Restarting, perhaps on an older redis.conf: check it once it is ready.
		r.redisPasswordsChecked.Delete(key)
	}
	if !redisReady || r.RedisAdmin == nil || !metav1.IsControlledBy(redis, project) {
		return 0
	}
	if checked, ok := r.redisPasswordsChecked.Load(key); ok && time.Since(checked.(time.Time)) < redisPasswordsRecheck {
		return 0
	}
	accept := builders.RedisAccepted(redis)
	changed, err := r.RedisAdmin.MatchPasswords(ctx, project, redis, accept)
	if refusedPermission(err) {
		// A Redis started from a redis.conf older than the operator's ACL GETUSER
		// grant. Setting every user's password gives the operator that grant too.
		if err = r.RedisAdmin.SetPasswords(ctx, project, redis, accept); err == nil {
			logf.FromContext(ctx).Info("Redis ran on an older redis.conf; it accepts the Secret's passwords alone again")
			r.redisPasswordsChecked.Store(key, time.Now())
			return 0
		}
	}
	if err != nil {
		// Often a Redis just made ready that its Service does not route to yet.
		logf.FromContext(ctx).Info("could not check the passwords Redis accepts; trying again", "error", err.Error())
		return rotationRecheck
	}
	if len(changed) > 0 {
		logf.FromContext(ctx).Info("Redis accepted other passwords than its Secret's; it accepts the Secret's alone again",
			"users", changed)
	}
	r.redisPasswordsChecked.Store(key, time.Now())
	return 0
}

// podsOnOldPassword counts the project's pods that sign in to Redis with other
// passwords than those `passwordID` names (stopping ones too: they still use them
// while they drain), and why one cannot start, if a pod has no node to run on.
func (r *CanyonProjectReconciler) podsOnOldPassword(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, passwordID string,
) (int, string, error) {
	selector := map[string]string{builders.LabelProject: project.Name}
	pods := &corev1.PodList{}
	if err := r.List(ctx, pods, client.InNamespace(project.Namespace), client.MatchingLabels(selector)); err != nil {
		return 0, "", err
	}
	old := 0
	for _, pod := range pods.Items {
		if signsIn, ok := pod.Annotations[builders.RedisLoginAnnotation]; ok && signsIn != passwordID {
			old++
		}
	}
	if old == 0 {
		return 0, "", nil
	}
	problem, err := unschedulable(ctx, r.Client, project.Namespace, selector)
	return old, problem, err
}

// reportEnded reports rotation `request` rotated when its Secret says it ended but the
// status still says it runs: the reconcile that ended it failed later, before the
// status was saved.
func reportEnded(project *canyonosv1alpha1.CanyonProject, request string) {
	status := project.Status.RedisPasswordRotation
	if request == "" || status == nil || status.Request != request ||
		status.State == canyonosv1alpha1.RedisPasswordRotated || status.State == canyonosv1alpha1.RedisPasswordRefused {
		return
	}
	setRotation(project, request, canyonosv1alpha1.RedisPasswordRotated, "the old passwords no longer work")
}

// setRotation records how far rotation `request` got, in status.redisPasswordRotation
// and ConditionRedisPasswordRotated.
func setRotation(
	project *canyonosv1alpha1.CanyonProject, request string, state canyonosv1alpha1.RedisPasswordRotationState,
	message string,
) {
	project.Status.RedisPasswordRotation = &canyonosv1alpha1.RedisPasswordRotationStatus{
		Request: request, State: state, Message: message,
	}
	status := metav1.ConditionFalse
	if state == canyonosv1alpha1.RedisPasswordRotated {
		status = metav1.ConditionTrue
	}
	meta.SetStatusCondition(&project.Status.Conditions, metav1.Condition{
		Type: ConditionRedisPasswordRotated, Status: status, Reason: string(state), Message: message,
		ObservedGeneration: project.Generation,
	})
}
