# Grafana Cloud dashboard synchronization

Use the [workflow contract](workflow-contracts.md#grafana-dashboard-syncyml) with a protected main branch and one GitHub Environment per stack. Existing consumers do nothing. No SSH, database, image or telemetry ingestion access is involved.

## Caller

Replace RELEASE with the reviewed immutable toolkit tag. Run the first job on pull requests. Add the second after the corresponding successful VPS deployment. For a standalone workflow_dispatch on main reuse the second job without needs and gate it on the selected environment and opt-in flag. Never accept a revision from the operator.

```yaml
  dashboards-check:
    permissions:
      contents: read
      actions: read
      deployments: read
    uses: chukwuemekanweke/devops-toolkit/.github/workflows/grafana-dashboard-sync.yml@RELEASE

  sync:
    needs: deploy
    if: github.event_name == 'push' && github.ref == 'refs/heads/main' && needs.deploy.result == 'success' && vars.SYNC_ENABLED == 'true'
    permissions:
      contents: read
      actions: read
      deployments: read
    uses: chukwuemekanweke/devops-toolkit/.github/workflows/grafana-dashboard-sync.yml@RELEASE
    with:
      validate-only: false
      environment: development
      stack-name: example-development
    secrets:
      GRAFANA_SERVICE_ACCOUNT_TOKEN: ${{ secrets.GRAFANA_SERVICE_ACCOUNT_TOKEN }}
```

## Configure each Environment

1. Restrict deployments to main. Use a dedicated Environment for this stack and serialize application releases. The sync job uses deployment: false so it consumes protected settings without recording a new application deployment. Use native protection rules compatible with [this mode](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/deploy-to-environment).
2. In Grafana Administration, create a service account and expiring token per environment. Store it only as the Environment secret GRAFANA_SERVICE_ACCOUNT_TOKEN. The same-named Environment secret takes precedence inside the called job. Grant data source read for configured UIDs, folder read and create, and dashboard read, create and write in the managed folder. Remove folder creation after bootstrap where possible. No delete, admin, ingestion or data source write. Review inherited folder access. Rotate before expiry.
3. Set GRAFANA_URL to the stack origin (https://example.grafana.net), GRAFANA_NAMESPACE to stacks-123 using the [instance ID](https://grafana.com/docs/grafana-cloud/learn-and-build/developer-resources/api-reference/http-api/apis/), and GRAFANA_TARGET to JSON such as
   `{"isolated":"Example - development","sources":{"Logs":"example-logs"},"selectors":{"service":["Example.Api"]}}`.
   Copy UIDs from Connections / Data sources. Only confirm isolated after verifying that every source reads just this application and environment, including Explore. The value must match the exact project, space, hyphen, space and Environment name. This is an operator assertion. The API verifies source identity and type but cannot prove tenant boundaries. Use separate tenants or stacks when needed. Filters and tags do not control access.
4. Copy [the example configuration](../examples/grafana/config.json) to .github/grafana-dashboards.json and supply classic dashboards under the selected directory. Map each local source UID to its Grafana plugin type. Both target maps must match the configured keys exactly. Selector rules match compact label="value" or label=~"value" in query fields. Supply literal lists, one item for equality. Regex alternatives escape dots. Use stable local UIDs and explicit data sources. Avoid implicit defaults, dynamic data source names and external dashboard links. Keep both maps empty for selectors if unnecessary.

## Operation and recovery

The job verifies the latest GitHub deployment, its successful status and linked Actions job against the main push workflow, stack, environment and SHA. Automatic runs must match that SHA. Manual runs check out that deployed revision, even when main has advanced. Missing, failed or ambiguous evidence blocks synchronization. Restore reliable deployment evidence through the normal deployment process. Do not bypass checks after out-of-band host changes.

One sync runs per repository and environment. The guard repeats before each write including retries. A deployment can change during an in-flight HTTP call. Keep application rollout serialized and retry the active release if interrupted. GitHub may replace pending jobs.

One root folder per project and environment uses a stable hash suffix. The helper scopes dashboard UIDs, tags, links and encoded Explore panes in memory. It reads the [v1 classic API](https://grafana.com/docs/grafana/latest/developer-resources/api-reference/http-api/dashboard/) by metadata.name. Updates require both the expected folder annotation and ownership tag. Keep these markers intact. A marker is not an access control. Folder title mismatches and unmanaged objects stop the run. PUT preserves resourceVersion so concurrent edits can conflict. Comparison excludes the API envelope and top-level id, uid, version and iteration. Review server normalization on the target stack.

No automatic deletion or rollback. Review orphaned dashboards manually after removal or renaming. HTTP timeout is 15 seconds, at most three attempts for transient errors with Retry-After up to 60 seconds. Inspect the job summary, correct access, configuration or conflicts, then dispatch again. Writes may have succeeded before a timeout. The next read reconciles them. A failed sync leaves deployment evidence intact but can turn the overall run red.

Before promotion, rehearse creation, unchanged replay, one edit, removal, denied access and recovery on a non-production stack. Check version history, query results, links and cross-environment isolation.
