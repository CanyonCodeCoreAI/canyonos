/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package controller

import (
	"context"
	"fmt"
	"net/http"
	"sync"
	"time"

	"sigs.k8s.io/controller-runtime/pkg/reconcile"
)

// reconcileStallLimit is how long one reconcile may run before /healthz fails and
// Kubernetes restarts the operator.
const reconcileStallLimit = 15 * time.Minute

// stalls holds when each reconcile in progress started, by a number of its own.
var stalls = struct {
	sync.Mutex
	next    uint64
	started map[uint64]time.Time
}{started: map[uint64]time.Time{}}

// watched runs `r`'s reconciles where StallCheck sees them.
func watched(r reconcile.Reconciler) reconcile.Reconciler {
	return reconcile.Func(func(ctx context.Context, req reconcile.Request) (reconcile.Result, error) {
		stalls.Lock()
		id := stalls.next
		stalls.next++
		stalls.started[id] = time.Now()
		stalls.Unlock()
		defer func() {
			stalls.Lock()
			delete(stalls.started, id)
			stalls.Unlock()
		}()
		return r.Reconcile(ctx, req)
	})
}

// StallCheck is the operator's /healthz check: it fails once a reconcile has run
// longer than reconcileStallLimit.
func StallCheck(_ *http.Request) error {
	stalls.Lock()
	defer stalls.Unlock()
	for _, started := range stalls.started {
		if time.Since(started) > reconcileStallLimit {
			return fmt.Errorf("a reconcile has run since %s", started.Format(time.RFC3339))
		}
	}
	return nil
}
