// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import type { ComponentProps } from 'react';

import { Input } from '@repo/ui/shadcn/input';
import { cn } from '@repo/ui/utils';

/** A number input in USD, with a `$` before the value. */
export function UsdInput({ className, ...props }: ComponentProps<typeof Input>) {
  return (
    <span className="relative">
      <span
        className="text-muted-foreground pointer-events-none absolute inset-y-0 left-2.5 grid place-items-center text-xs"
        aria-hidden
      >
        $
      </span>
      <Input
        type="number"
        step="any"
        min="0"
        className={cn('text-foreground pl-5.5 tabular-nums', className)}
        {...props}
      />
    </span>
  );
}
