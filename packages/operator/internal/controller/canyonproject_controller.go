/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package controller

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"sync"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
	"github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/internal/builders"
)

const (
	ConditionReady           = "Ready"
	ConditionRedisReady      = "RedisReady"
	ConditionControllerReady = "ControllerReady"
	ConditionEndpointReady   = "EndpointReady"
	// ConditionScalingConflict on a CanyonAgent: something besides the global
	// controller scales it.
	ConditionScalingConflict = "ScalingConflict"

	// reasonStarting: created, its pods not ready yet.
	reasonStarting = "Starting"
	// redisExternal is a project using a Redis the cluster already has.
	redisExternal = builders.RedisModeExternal
)

// CanyonProjectReconciler keeps each project's own pieces as its CanyonProject says.
type CanyonProjectReconciler struct {
	client.Client
	Scheme *runtime.Scheme
	// APIReader reads Secrets straight from the API server: the operator never
	// caches them, which would mean listing and watching every Secret it can see.
	APIReader         client.Reader
	OperatorNamespace string
	// DashboardNamespace is the cluster dashboard's, empty for none: its API may read
	// each project's Redis, and each global controller sends it telemetry.
	DashboardNamespace string
	RedisImage         string
	// ControllerImage is the canyonos-core image matching this operator's release.
	ControllerImage string
	// RedisFor opens a project's Redis, where the endpoint's replica is written.
	RedisFor RedisFor
	// RedisLogin names the password of an external Redis, so the project's pods
	// restart when it changes; nil leaves them as they are.
	RedisLogin RedisLogin
	// RedisAdmin changes the passwords a project's internal Redis accepts, for a
	// rotation; nil rotates nothing.
	RedisAdmin RedisAdmin
	// redisPasswordsChecked is when keepRedisPasswords last found each project's Redis
	// on its Secret's passwords, by project (client.ObjectKey to time.Time).
	redisPasswordsChecked sync.Map
	// PlatformUsers runs the project's pods under the user IDs the platform assigns
	// (OpenShift) instead of the ones its images expect (builders.UsePlatformUsers).
	PlatformUsers bool
}

// +kubebuilder:rbac:groups=canyonos.canyoncode.ai,resources=canyonprojects,verbs=get;list;watch;update;patch
// +kubebuilder:rbac:groups=canyonos.canyoncode.ai,resources=canyonprojects/status,verbs=get;update;patch
// +kubebuilder:rbac:groups=canyonos.canyoncode.ai,resources=canyonprojects/finalizers,verbs=update
// Delete: a deletion stops the endpoint, an agent's pods and a project's agents first.
// +kubebuilder:rbac:groups=apps,resources=statefulsets,verbs=get;list;watch;create;update;patch;delete
// +kubebuilder:rbac:groups=canyonos.canyoncode.ai,resources=canyonagents,verbs=delete
// +kubebuilder:rbac:groups="",resources=services,verbs=get;list;watch;create;update;patch
// +kubebuilder:rbac:groups=networking.k8s.io,resources=networkpolicies,verbs=get;list;watch;create;update;patch
// The endpoint's Ingress a project had before the CanyonOS API took its calls is removed.
// +kubebuilder:rbac:groups=networking.k8s.io,resources=ingresses,verbs=get;list;watch;delete
// Secrets and ConfigMaps: read by name only -- no list or watch. Update: the project's
// API key Secret follows spec.auth, and a password rotation changes its Redis Secret.
// +kubebuilder:rbac:groups="",resources=secrets,verbs=get;create;update
// +kubebuilder:rbac:groups="",resources=configmaps,verbs=get
// +kubebuilder:rbac:groups=apps,resources=deployments,verbs=get;list;watch;create;update;patch
// +kubebuilder:rbac:groups="",resources=serviceaccounts,verbs=get;list;watch;create;update;patch
// +kubebuilder:rbac:groups=rbac.authorization.k8s.io,resources=roles;rolebindings,verbs=get;list;watch;create;update;patch
// The global controller's Role grants these; Kubernetes lets the operator grant only
// what it holds itself.
// +kubebuilder:rbac:groups=canyonos.canyoncode.ai,resources=canyonagents/scale,verbs=get;patch
// +kubebuilder:rbac:groups="",resources=pods,verbs=get;list;delete
// +kubebuilder:rbac:groups=metrics.k8s.io,resources=pods,verbs=get;list

// Reconcile makes the project's Redis, global controller and endpoint match its
// CanyonProject. It is called with only the project's name and looks at everything
// afresh each time, so running it again changes nothing that is already right.
func (r *CanyonProjectReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	log := logf.FromContext(ctx)

	project := &canyonosv1alpha1.CanyonProject{}
	if err := r.Get(ctx, req.NamespacedName, project); err != nil {
		// Gone: the objects it owned went with it (owner references).
		r.redisPasswordsChecked.Delete(req.NamespacedName)
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	if project.DeletionTimestamp != nil {
		result, err := r.finalizeProject(ctx, project)
		if err != nil {
			return retryOnConflict(err)
		}
		return result, nil
	}
	if err := addFinalizer(ctx, r.Client, project); err != nil {
		return retryOnConflict(err)
	}
	// Once, for a project made when a namespace ran one project: its objects of the
	// names every project then had go, replaced by those of its own names below.
	if err := r.removeLegacyObjects(ctx, project); err != nil {
		return retryOnConflict(err)
	}

	if err := r.reconcilePodsPolicy(ctx, project); err != nil {
		return retryOnConflict(err)
	}
	certificates, err := r.reconcileTLS(ctx, project)
	if err != nil {
		return retryOnConflict(err)
	}
	redisSecret, redisReady, err := r.reconcileRedis(ctx, project, certificates.redis)
	if err != nil {
		return retryOnConflict(err)
	}
	// Before the login is read: a rotation that starts here moves the pods below.
	rotationCheck := r.rotateRedisPassword(ctx, project, redisSecret, redisReady)
	login, err := r.redisLogin(ctx, project, redisSecret, redisReady)
	if err != nil {
		return ctrl.Result{}, err
	}
	gc, err := r.reconcileGC(ctx, project, redisReady, login, certificates.gc)
	if err != nil {
		return retryOnConflict(err)
	}
	endpoint, err := r.reconcileEndpoint(ctx, project, redisReady, login, certificates.endpoint)
	if err != nil {
		return retryOnConflict(err)
	}

	project.Status.ObservedGeneration = project.Generation
	redisWait := partState{reason: "NotReady", message: "Redis is not ready yet"}
	if !redisReady && project.Spec.Redis.Mode != redisExternal {
		if redisWait, err = r.starting(ctx, project, builders.RedisSelector(project), redisWait.message); err != nil {
			return ctrl.Result{}, err
		}
		if redisWait.reason == reasonStarting {
			redisWait.reason = "NotReady"
		}
	}
	setCondition(&project.Status.Conditions, project.Generation, ConditionRedisReady, redisReady, redisWait.reason, redisWait.message)
	setCondition(&project.Status.Conditions, project.Generation, ConditionControllerReady, gc.ready, gc.reason, gc.message)
	setCondition(&project.Status.Conditions, project.Generation, ConditionEndpointReady,
		endpoint.ready, endpoint.reason, endpoint.message)
	setCondition(&project.Status.Conditions, project.Generation, ConditionReady,
		redisReady && gc.ready && endpoint.ready, "NotReady",
		"waiting for Redis, the global controller and the endpoint")
	if err := r.Status().Update(ctx, project); err != nil {
		return retryOnConflict(err)
	}
	log.V(1).Info("reconciled", "redisReady", redisReady, "controllerReady", gc.ready, "endpointReady", endpoint.ready)
	next, err := nextCheck(ctx, r.Client, project.Namespace, builders.EndpointSelector(project))
	if err != nil {
		return ctrl.Result{}, err
	}
	if rotationCheck > 0 {
		next = min(next, rotationCheck)
	}
	return ctrl.Result{RequeueAfter: next}, nil
}

// retryOnConflict turns a write made from a stale copy (someone, often Kubernetes
// itself, changed the object since it was read) into a quiet retry; anything else is
// a real error.
func retryOnConflict(err error) (ctrl.Result, error) {
	if apierrors.IsConflict(err) {
		return ctrl.Result{RequeueAfter: time.Second}, nil
	}
	return ctrl.Result{}, err
}

// partState is whether a part of the project (the global controller, the endpoint)
// runs, and why not when it doesn't.
type partState struct {
	ready           bool
	reason, message string
}

// redisLogin names the password the project's pods sign in to Redis with, once Redis
// is ready: the one in `redisSecret` for its own Redis (nil for an external one).
func (r *CanyonProjectReconciler) redisLogin(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, redisSecret *corev1.Secret, redisReady bool,
) (string, error) {
	switch {
	case !redisReady || r.RedisLogin == nil:
		return "", nil
	case redisSecret != nil:
		return builders.RedisPasswordID(redisSecret), nil
	default:
		return r.RedisLogin(ctx, project)
	}
}

// reconcileGC runs the project's global controller once its Redis is ready: started
// earlier, it would only wait for Redis.
func (r *CanyonProjectReconciler) reconcileGC(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, redisReady bool, login, certificate string,
) (partState, error) {
	if !redisReady {
		return partState{reason: "WaitingForRedis", message: "starts once Redis is ready"}, nil
	}

	wantAccount := builders.GCServiceAccount(project)
	account := &corev1.ServiceAccount{ObjectMeta: objectMeta(wantAccount.ObjectMeta)}
	if err := r.ensure(ctx, project, account, func() { account.Labels = wantAccount.Labels }); err != nil {
		return partState{}, err
	}
	wantRole := builders.GCRole(project)
	role := &rbacv1.Role{ObjectMeta: objectMeta(wantRole.ObjectMeta)}
	if err := r.ensure(ctx, project, role, func() {
		role.Labels = wantRole.Labels
		role.Rules = wantRole.Rules
	}); err != nil {
		return partState{}, err
	}
	wantBinding := builders.GCRoleBinding(project)
	binding := &rbacv1.RoleBinding{ObjectMeta: objectMeta(wantBinding.ObjectMeta)}
	if err := r.ensure(ctx, project, binding, func() {
		binding.Labels = wantBinding.Labels
		binding.RoleRef = wantBinding.RoleRef // fixed after creation; always the same here
		binding.Subjects = wantBinding.Subjects
	}); err != nil {
		return partState{}, err
	}

	wantKey := builders.APIKeySecret(project)
	key := &corev1.Secret{ObjectMeta: objectMeta(wantKey.ObjectMeta)}
	if err := r.ensure(ctx, project, key, func() {
		key.Labels = wantKey.Labels
		key.Type = wantKey.Type
		key.Data = wantKey.Data
	}); err != nil {
		return partState{}, err
	}

	want := builders.GCDeployment(project, r.controllerImage(project), r.DashboardNamespace)
	builders.StampRedisLogin(&want.Spec.Template, login)
	builders.StampTLS(&want.Spec.Template, certificate)
	builders.StampAPIKey(&want.Spec.Template, builders.SecretVersion(key))
	if r.PlatformUsers {
		builders.UsePlatformUsers(&want.Spec.Template)
	}
	deployment := &appsv1.Deployment{ObjectMeta: objectMeta(want.ObjectMeta)}
	if err := r.ensure(ctx, project, deployment, func() {
		deployment.Labels = want.Labels
		deployment.Spec.Replicas = want.Spec.Replicas
		deployment.Spec.Strategy = want.Spec.Strategy
		deployment.Spec.Template = want.Spec.Template
		if deployment.CreationTimestamp.IsZero() {
			deployment.Spec.Selector = want.Spec.Selector // cannot change once created
		}
	}); err != nil {
		return partState{}, err
	}

	// The pod waits for its ConfigMap; say so instead of leaving it a mystery.
	err := r.APIReader.Get(ctx, client.ObjectKey{Namespace: project.Namespace, Name: project.Spec.ConfigRef},
		&corev1.ConfigMap{})
	if apierrors.IsNotFound(err) {
		return partState{reason: "ConfigMissing", message: fmt.Sprintf(
			"ConfigMap %q (spec.configRef) does not exist", project.Spec.ConfigRef)}, nil
	}
	if err != nil {
		return partState{}, err
	}
	if deployment.Status.AvailableReplicas < 1 {
		return r.starting(ctx, project, builders.GCSelector(project), "the global controller is starting")
	}
	return partState{ready: true}, nil
}

// reconcileEndpoint runs the endpoint once Redis is ready, and writes its replica
// and routing entry there, as for an agent.
func (r *CanyonProjectReconciler) reconcileEndpoint(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, redisReady bool, login, certificate string,
) (partState, error) {
	if !redisReady {
		return partState{reason: "WaitingForRedis", message: "starts once Redis is ready"}, nil
	}

	wantService := builders.EndpointHeadlessService(project)
	service := &corev1.Service{ObjectMeta: objectMeta(wantService.ObjectMeta)}
	if err := r.ensure(ctx, project, service, func() {
		service.Labels = wantService.Labels
		service.Spec.PublishNotReadyAddresses = wantService.Spec.PublishNotReadyAddresses
		service.Spec.Selector = wantService.Spec.Selector
		service.Spec.Ports = wantService.Spec.Ports
		if service.CreationTimestamp.IsZero() {
			service.Spec.ClusterIP = wantService.Spec.ClusterIP // cannot change once created
		}
	}); err != nil {
		return partState{}, err
	}
	if err := r.removeEndpointHTTP(ctx, project); err != nil {
		return partState{}, err
	}

	target := agentPods{
		name: builders.EndpointAgentName, workload: builders.EndpointWorkload(project.Name),
		selector: builders.EndpointSelector(project),
	}
	if err := releaseLost(ctx, r.Client, project.Namespace, target.selector); err != nil {
		return partState{}, err
	}
	want := builders.EndpointStatefulSet(project, r.controllerImage(project))
	builders.StampRedisLogin(&want.Spec.Template, login)
	builders.StampTLS(&want.Spec.Template, certificate)
	if r.PlatformUsers {
		builders.UsePlatformUsers(&want.Spec.Template)
	}
	statefulSet := &appsv1.StatefulSet{}
	err := r.Get(ctx, client.ObjectKeyFromObject(want), statefulSet)
	if client.IgnoreNotFound(err) != nil {
		return partState{}, err
	}
	plan, err := planWorkload(ctx, r.Client, statefulSet, target, *want.Spec.Replicas)
	if err != nil {
		return partState{}, err
	}
	statefulSet = &appsv1.StatefulSet{ObjectMeta: objectMeta(want.ObjectMeta)}
	if err := r.ensure(ctx, project, statefulSet, func() {
		statefulSet.Labels = want.Labels
		if statefulSet.CreationTimestamp.IsZero() {
			statefulSet.Spec = want.Spec
			return
		}
		statefulSet.Spec.Replicas = &plan.replicas
		statefulSet.Spec.UpdateStrategy = want.Spec.UpdateStrategy
		statefulSet.Spec.Template = want.Spec.Template
	}); err != nil {
		return partState{}, err
	}
	if err := replaceNext(ctx, r.Client, plan); err != nil {
		return partState{}, err
	}

	if err := publishReplicas(ctx, r.Client, r.RedisFor, project, target, 1); err != nil {
		return partState{}, fmt.Errorf("writing the endpoint's replica to the project's Redis: %w", err)
	}

	if statefulSet.Status.ReadyReplicas < 1 {
		return r.starting(ctx, project, builders.EndpointSelector(project), "the endpoint is starting")
	}
	return partState{ready: true}, nil
}

// starting says why a part of the project is not ready yet: no node for its pod, or
// still starting.
func (r *CanyonProjectReconciler) starting(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, selector map[string]string, message string,
) (partState, error) {
	problem, err := unschedulable(ctx, r.Client, project.Namespace, selector)
	if err != nil || problem != "" {
		return partState{reason: reasonUnschedulable, message: problem}, err
	}
	return partState{reason: reasonStarting, message: message}, nil
}

// controllerImage is the canyonos-core image the project's own pods run: the
// project's mirror override, else the one matching this operator.
func (r *CanyonProjectReconciler) controllerImage(project *canyonosv1alpha1.CanyonProject) string {
	if project.Spec.ControllerImage != "" {
		return project.Spec.ControllerImage
	}
	return r.ControllerImage
}

// removeEndpointHTTP deletes the HTTP Service and Ingress the project's endpoint had
// before the CanyonOS API took its calls. Only those it made: someone else's object of
// that name is not ours.
func (r *CanyonProjectReconciler) removeEndpointHTTP(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject,
) error {
	name := builders.EndpointName(project.Name)
	if err := deleteControlled(ctx, r.Client, project, &corev1.Service{}, name); err != nil {
		return err
	}
	return deleteControlled(ctx, r.Client, project, &networkingv1.Ingress{}, name)
}

// endpointOfPod wakes the project whose endpoint or Redis a pod is, so the endpoint
// turning ready or stopping reaches routing at once, and a Redis of the new name
// starts as soon as the old one's pod is gone.
func (r *CanyonProjectReconciler) endpointOfPod(_ context.Context, obj client.Object) []reconcile.Request {
	podLabels := obj.GetLabels()
	component := podLabels[builders.LabelName]
	if (component != builders.WorkloadComponent && component != builders.RedisComponent) ||
		podLabels[builders.LabelProject] == "" {
		return nil
	}
	return []reconcile.Request{{NamespacedName: types.NamespacedName{
		Namespace: obj.GetNamespace(), Name: podLabels[builders.LabelProject],
	}}}
}

// reconcileRedis returns the project's Redis Secret (nil for an external Redis) and
// whether its Redis is ready to use. certificate is the SecretVersion of its
// certificate.
func (r *CanyonProjectReconciler) reconcileRedis(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, certificate string,
) (*corev1.Secret, bool, error) {
	if project.Spec.Redis.Mode == redisExternal {
		// Nothing to run: the customer's Redis, reached at the address they gave.
		project.Status.RedisAddress = fmt.Sprintf(
			"%s:%d", project.Spec.Redis.Host, project.Spec.Redis.Port,
		)
		return nil, true, nil
	}

	secret, err := r.ensureRedisSecret(ctx, project)
	if err != nil {
		return nil, false, err
	}
	// The project's Redis made when a namespace ran one project: its disk carries over,
	// mounted once its old pod is gone (two Redis servers must never write one disk).
	claim, waiting, err := r.legacyRedisClaim(ctx, project)
	if err != nil || waiting {
		return nil, false, err
	}
	want := builders.RedisStatefulSet(project, r.RedisImage, string(secret.UID))
	builders.UseClaim(want, claim)
	builders.StampTLS(&want.Spec.Template, certificate)
	if r.PlatformUsers {
		builders.UsePlatformUsers(&want.Spec.Template)
	}
	statefulSet := &appsv1.StatefulSet{ObjectMeta: objectMeta(want.ObjectMeta)}
	if err := r.ensure(ctx, project, statefulSet, func() {
		statefulSet.Labels = want.Labels
		if statefulSet.CreationTimestamp.IsZero() {
			statefulSet.Spec = want.Spec
			return
		}
		// The selector and volume claims cannot change once created.
		statefulSet.Spec.Replicas = want.Spec.Replicas
		statefulSet.Spec.Template = want.Spec.Template
		statefulSet.Spec.PersistentVolumeClaimRetentionPolicy = want.Spec.PersistentVolumeClaimRetentionPolicy
	}); err != nil {
		return nil, false, err
	}

	wantService := builders.RedisService(project)
	service := &corev1.Service{ObjectMeta: objectMeta(wantService.ObjectMeta)}
	if err := r.ensure(ctx, project, service, func() {
		service.Labels = wantService.Labels
		service.Spec.Selector = wantService.Spec.Selector
		service.Spec.Ports = wantService.Spec.Ports
	}); err != nil {
		return nil, false, err
	}

	if err := r.ensurePolicy(ctx, project,
		builders.RedisNetworkPolicy(project, r.OperatorNamespace, r.DashboardNamespace)); err != nil {
		return nil, false, err
	}

	project.Status.RedisAddress = builders.RedisAddress(project)
	return secret, statefulSet.Status.ReadyReplicas >= 1, nil
}

// ensurePolicy creates the NetworkPolicy `want`, or brings it in line with it.
func (r *CanyonProjectReconciler) ensurePolicy(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, want *networkingv1.NetworkPolicy,
) error {
	policy := &networkingv1.NetworkPolicy{ObjectMeta: objectMeta(want.ObjectMeta)}
	return r.ensure(ctx, project, policy, func() {
		policy.Labels = want.Labels
		policy.Spec = want.Spec
	})
}

// reconcilePodsPolicy admits the project's pods to each other, and nobody else's
// (builders.PodsNetworkPolicy).
func (r *CanyonProjectReconciler) reconcilePodsPolicy(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject,
) error {
	return r.ensurePolicy(ctx, project,
		builders.PodsNetworkPolicy(project, r.OperatorNamespace, r.DashboardNamespace))
}

// ensureRedisSecret returns the project's Redis Secret, creating it with a new random
// password for each user the first time. A rotation changes its passwords in place;
// deleting it makes a new one, and Redis and the pods then restart on new passwords.
// A Secret from before Redis had a user for each component (one password, and a
// redis.conf with requirepass) is replaced the same way: Redis keeps its data on its
// disk, and restarts with the users. A redis.conf an older operator wrote gets this
// one's settings and permissions, with the same passwords; Redis restarts once to read
// it (builders.RedisSettingsAnnotation).
func (r *CanyonProjectReconciler) ensureRedisSecret(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject,
) (*corev1.Secret, error) {
	secret := &corev1.Secret{}
	err := r.APIReader.Get(ctx, client.ObjectKey{Namespace: project.Namespace, Name: builders.RedisName(project.Name)}, secret)
	switch {
	case err == nil && len(builders.RedisCurrent(secret)) == len(builders.RedisUsers):
		want := builders.RedisConfig(builders.RedisAccepted(secret))
		if !metav1.IsControlledBy(secret, project) || string(secret.Data[builders.RedisConfigKey]) == want {
			return secret, nil
		}
		updated := secret.DeepCopy()
		if updated.Data == nil {
			updated.Data = map[string][]byte{}
		}
		updated.Data[builders.RedisConfigKey] = []byte(want)
		if err := r.Update(ctx, updated); err != nil {
			return nil, err
		}
		return updated, nil
	case err == nil:
		if !metav1.IsControlledBy(secret, project) {
			return nil, fmt.Errorf("the Redis Secret %q already exists and is not managed by CanyonOS; rename or remove it",
				secret.Name)
		}
		logf.FromContext(ctx).Info("replacing the project's Redis Secret with one that has a password for each user")
		if err := client.IgnoreNotFound(r.Delete(ctx, secret, client.Preconditions{UID: &secret.UID})); err != nil {
			return nil, err
		}
	case !apierrors.IsNotFound(err):
		return nil, err
	}
	passwords, id, err := newRedisPasswords()
	if err != nil {
		return nil, err
	}
	secret = builders.RedisSecret(project, passwords, id)
	if err := controllerutil.SetControllerReference(project, secret, r.Scheme); err != nil {
		return nil, err
	}
	if err := r.Create(ctx, secret); err != nil {
		return nil, err
	}
	return secret, nil
}

// ensure creates obj or brings it in line with `desired`, owned by the project.
func (r *CanyonProjectReconciler) ensure(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, obj client.Object, desired func(),
) error {
	return ensureOwned(ctx, r.Client, r.Scheme, project, obj, desired)
}

// ensureOwned creates obj or brings it in line with `desired`, controlled by owner,
// so Kubernetes removes it with its owner. An object of that name that CanyonOS did
// not create is the customer's: it is never adopted or changed.
func ensureOwned(
	ctx context.Context, c client.Client, scheme *runtime.Scheme, owner, obj client.Object, desired func(),
) error {
	_, err := controllerutil.CreateOrUpdate(ctx, c, obj, func() error {
		if created := obj.GetCreationTimestamp(); !created.IsZero() && !metav1.IsControlledBy(obj, owner) {
			return fmt.Errorf("%s %q already exists and is not managed by CanyonOS; rename or remove it",
				obj.GetObjectKind().GroupVersionKind().Kind, obj.GetName())
		}
		desired()
		return controllerutil.SetControllerReference(owner, obj, scheme)
	})
	return err
}

// SetupWithManager reconciles a project when it changes, when anything it owns
// changes (a deleted Service is put back; Redis turning ready updates the status),
// and when its endpoint's pod does.
// Secrets are not watched: that would cache every Secret the operator can see.
func (r *CanyonProjectReconciler) SetupWithManager(mgr ctrl.Manager) error {
	return ctrl.NewControllerManagedBy(mgr).
		For(&canyonosv1alpha1.CanyonProject{}).
		Owns(&appsv1.StatefulSet{}).
		Owns(&corev1.Service{}).
		Owns(&networkingv1.NetworkPolicy{}).
		Owns(&appsv1.Deployment{}).
		Owns(&corev1.ServiceAccount{}).
		Owns(&rbacv1.Role{}).
		Owns(&rbacv1.RoleBinding{}).
		Watches(&corev1.Pod{}, handler.EnqueueRequestsFromMapFunc(r.endpointOfPod)).
		Named("canyonproject").
		Complete(watched(r))
}

// setCondition records one condition: True/Ready, or False with why not.
func setCondition(
	conditions *[]metav1.Condition, generation int64, kind string, ok bool, reason, message string,
) {
	condition := metav1.Condition{
		Type:               kind,
		Status:             metav1.ConditionFalse,
		Reason:             reason,
		Message:            message,
		ObservedGeneration: generation,
	}
	if ok {
		condition.Status = metav1.ConditionTrue
		condition.Reason = "Ready"
		condition.Message = ""
	}
	meta.SetStatusCondition(conditions, condition)
}

func objectMeta(from metav1.ObjectMeta) metav1.ObjectMeta {
	return metav1.ObjectMeta{Name: from.Name, Namespace: from.Namespace}
}

// newRedisPasswords is a new random password for each Redis user, and a random id
// naming them (builders.RedisPasswordIDAnnotation), which says nothing about them.
func newRedisPasswords() (map[string]string, string, error) {
	passwords := map[string]string{}
	for _, user := range builders.RedisUsers {
		password, err := randomPassword()
		if err != nil {
			return nil, "", err
		}
		passwords[user] = password
	}
	id := make([]byte, 8)
	if _, err := rand.Read(id); err != nil {
		return nil, "", err
	}
	return passwords, hex.EncodeToString(id), nil
}

func randomPassword() (string, error) {
	raw := make([]byte, 32)
	if _, err := rand.Read(raw); err != nil {
		return "", err
	}
	return hex.EncodeToString(raw), nil
}
