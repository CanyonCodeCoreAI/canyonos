CREATE TABLE "workflow_requests" (
	"request_id" text PRIMARY KEY NOT NULL,
	"workflow_group_id" uuid NOT NULL,
	"workflow_id" text NOT NULL,
	"created_at" timestamp with time zone DEFAULT now() NOT NULL
);
--> statement-breakpoint
CREATE INDEX "idx_workflow_requests_workflow" ON "workflow_requests" USING btree ("workflow_id");--> statement-breakpoint
CREATE INDEX "idx_workflow_requests_created" ON "workflow_requests" USING btree ("created_at");