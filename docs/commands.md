# Command reference

The `solradm` CLI exposes a large collection of sub‑commands. The lists below describe each command and all available options in detail.

## `context`
Manage contexts that describe how the CLI connects to Solr and ZooKeeper.

### `current`
Print the currently active context.

### `switch <name>`
Activate an existing context.

*Arguments*
- `<name>` – name of the context to use. Autocompletes from known contexts.

### `open-config`
Open the configuration directory in your operating system's file explorer and highlight the settings file.

### Repository management
The nested `repo` commands handle context repositories shared across users.

#### `repo create <path>`
Create a new repository file and register it.
- `<path>` – filesystem path where the repository YAML will be created.

#### `repo add <path>`
Register a new repository file.
- `<path>` – filesystem path to a repository YAML file. Must exist and contain a `contexts.available` list.

#### `repo remove <path>`
Remove a previously configured repository.
- `<path>` – repository file to unregister.

#### `repo list`
Display every configured repository and the contexts they provide.

#### `repo open <path>`
Open the repository location in the file explorer.
- `<path>` – path of the repository to open. Must already be configured.

### `config-dir <path>`
Update the default directory that holds configuration templates used by other commands.
- `<path>` – directory that contains `root` and `configsets` subdirectories.

### `connect <zk> [--kubecontext <name>]`
Connect to an arbitrary ZooKeeper host without saving it.
- `<zk>` – ZooKeeper address of the temporary context.
- `--kubecontext <name>` – optional Kubernetes context to associate with the connection. Autocompletes from local kubeconfig.

### `connect-current`
Resolve the current Kubernetes context, find the `zk-nodeport` service in that namespace and connect using its externally exposed port. Useful when clusters are accessed through NodePort services.

### `save <name>`
Persist the current temporary context under a new name.
- `<name>` – desired context name. Fails if the current context is already persistent.

### `add <name> --zk <host> [--kubecontext <name>] [--interactive]`
Create a new named context and store it locally.
- `<name>` – name of the context.
- `--zk, -z <host>` – ZooKeeper address for the cluster.
- `--kubecontext, -k <name>` – optional Kubernetes context to map to the cluster.
- `--interactive` – start an interactive wizard that prompts for all fields.

### `edit <name> [--zk <host>] [--kubecontext <name>]`
Modify an existing context. The command automatically updates local configuration or the appropriate repository depending on where the context originated.
- `<name>` – context to update.
- `--zk, -z <host>` – new ZooKeeper host. If omitted the existing address is kept.
- `--kubecontext, -k <name>` – new Kubernetes context.

### `delete <name>`
Remove a saved context from local configuration or its source repository.
- `<name>` – name of the context to delete.

### `upload <name> --repo <path>`
Copy a local context into a configured repository.
- `<name>` – name of the context to upload.
- `--repo, -r <path>` – path of the target repository. Must already be listed by `repo add`.

### `list`
Print all known contexts and the locations from which they were loaded. The table marks the location that currently takes precedence with an asterisk.

## `auth`
Store credentials used to authenticate against Solr clusters.

### `edit`
Interactively prompt for username and password and save them to the configuration file.

### `view`
Print the stored credentials. Use with caution in shared terminals.

## `coll`
Interact with the Solr Collections API.

Most collection commands accept a rich set of filtering options provided by the CLI's filter system: `--collection`, `--shard`, `--replica-type`, `--replica-state` and `--replica-position` can be used to narrow down the affected replicas. The examples below focus on the specific options for each sub‑command.

`--replica-state` and `--exclude-replica-state` take one of `active`, `down`, `recovering`, `recovery_failed`, and may be repeated to match several states:

```bash
solradm coll depopulate --collection '^logs-' --replica-state down --replica-state recovery_failed --dry
```

### `depopulate`
Remove replicas from the selected collections.

### `populate [--node <regex>] [--exclude-node <regex>]`
Add replicas for the chosen collection across nodes.
- `--node` – regular expression selecting nodes that should receive replicas.
- `--exclude-node` – regular expression of nodes to skip.

### `create <name> --shards <count> (--conf <name> | --upload-conf <path>) [--populate] [--node <regex>]`
Create an empty collection.
- `<name>` – new collection name.
- `--shards` – number of shards to create.
- `--conf` – name of an existing configuration in ZooKeeper.
- `--upload-conf` – path to a configset to upload before creation; cannot be combined with `--conf`.
- `--populate` – if supplied the command immediately calls `populate` using the optional `--node` filter.

### `delete <pattern>`
Delete all collections matching a regular expression. Automatically removes replicas by calling `depopulate` first.
- `<pattern>` – regex against collection names.

### `list [--collection <regex>]`
Print a table of the collections in the current context: collection name, the aliases pointing at it and the name of its configuration in ZooKeeper. Read‑only; unlike most `coll` commands it does not prompt when no filter is given.
- `--collection, -c` – regular expression limiting the table to matching collection names.

### `reload [--coordinators/--no-coordinators]`
Reload cores for filtered replicas and optionally coordinator nodes.
- `--coordinators` – reload only coordinator nodes.
- `--no-coordinators` – reload only data nodes. If neither option is given both types are reloaded.

### `query <collection> <q> [--rows <n>] [--fl <fields>] [--start <n>] [--fq <query>] [--param <k=v>] [--debug]`
Execute a Lucene query and pretty‑print the results. Requests target coordinator nodes when available, falling back to the overseer.
- `<collection>` – target collection.
- `<q>` – query string.
- `--rows` – number of rows to return (default 10).
- `--fl` – comma‑separated list of fields to display (default `*`).
- `--start` – starting offset within the result set (default 0).
- `--fq` – repeatable filter query passed to Solr.
- `--param` – repeatable arbitrary query parameter of the form `name=value`.
- `--debug` – include the debug section from Solr in the output.

### `reindex --source <collection> --target <collection> [--source-context <ctx> | --source-parquet <glob>] [--target-context <ctx>[,<ctx>...]] [--handler <path>] [--fq <query>] [--commit] [--optimize] (--shards <spec> | --all)`
Reindex documents into one or more target collections using the DataImportHandler, reading from a source collection or from Parquet files. You must specify either `--shards` to target specific source shards or `--all` to reindex every shard from the source collection. The `--shards` option uses the shard number syntax (for example `1,3-5,2+3-7,+4-16`). With several target contexts the targets are filled at the same time and shown together.
- `--source` – collection to read from.
- `--target` – collection to write to.
- `--source-context` – optional context in which the source collection resides.
- `--target-context` – context of the target collection; comma separated for several targets (for example `control,version`).
- `--source-parquet` – read Parquet files (local path or `s3://` glob) instead of a collection. `{collection}` is replaced by the source collection and `{latest}` by the newest complete run written by `export-parquet`.
- `--source-where` – with `--source-parquet`, an SQL condition on the Parquet columns (the counterpart of `--fq`).
- `--source-partitions` – with `--source-parquet`, how many file groups to import, like source shards (default 2).
- `--handler` – path of the DataImportHandler, default `/dataimport`.
- `--fq` – repeatable filter query passed to the handler.
- `--shards, --source-shard` – limit reindexing to specific shards using shard number ranges, sequences, and lists (required unless `--all` is supplied).
- `--all` – reindex every source shard.
- `--commit` – request commit=true in full-import (default false); afterwards the target's root document count is compared with the number written.
- `--optimize` – request optimize=true in full-import (default false).
- `--max-docs`, `--readers`, `--writers`, `--batch-size`, `--retries`, `--mode strict|lenient` – settings of the multi-threaded data import handler, ignored by the classic DIH: at most this many root documents (split across source shards by size), threads per import, documents per update request, attempts per request, and whether rejected batches are split down to the bad documents (`strict`) or fail whole (`lenient`).
- `--yes, -y` – start without asking for confirmation.
- `--no-ui` – print progress lines instead of the interactive view.
- `--failed-ids-dir` – where `failed-ids-<target>-<collection>.txt` is written when documents are rejected (default the current directory).

### `export-parquet <collection>... --to <prefix> [--per-shard <n>] [--fq <query>] [--context <ctx> | --zk <hosts>] [--replica-types <types>] [--files <n>] [--row-group-size <n>]`
Write a stable sample of each collection, or all of it, to Parquet for `reindex --source-parquet`. Every shard is read on one replica with `distrib=false`, so the load on the cluster stays small. Each run writes `<prefix>/<UTC run id>/_bucket=N/data_0.parquet` and a `_SUCCESS` marker last. Needs the `parquet` extra (`pip install 'solradm[parquet]'`); DuckDB statements such as S3 credentials go under `parquet.duckdb_init` in the settings file.
- `<collection>...` – collections to export.
- `--to` – destination prefix, local or `s3://`; `{collection}` is replaced by each collection name.
- `--per-shard` – root documents to take from each shard, the same pseudo-random subset on every run; `0` exports everything (default 1000).
- `--fq` – repeatable filter query applied before sampling.
- `--context` / `--zk` – where to read from (default the current context).
- `--replica-types` – replica types to read from, most preferred first (default `PULL,TLOG,NRT`).
- `--files` – Parquet files per run; readers split work by file (default 16).
- `--row-group-size` – rows per Parquet row group (default 10000).

### `abort-reindex --collection <collection> [--handler <path>] (--shards <spec> | --all)`
Abort a running reindex operation on a collection using the DataImportHandler. You must specify either `--shards` to target specific shards or `--all` to abort reindex on every shard in the collection.
- `--collection, -c` – collection to abort reindex on.
- `--handler` – path of the DataImportHandler, default `/dataimport`.
- `--shards` – limit abort to specific shards using shard number ranges, sequences, and lists (required unless `--all` is supplied).
- `--all` – abort reindex on every shard in the collection.

## `backup`
Create or restore index backups via the Replication API. All backup commands honour the same filtering options as collection commands.

### `take [--location <path>] [--number-to-keep <n>] [--create-directories/--no-create-directories]`
Create backups for the selected replicas.
- `--location` – base directory on each node where backups will be stored (default `/mnt/backups`).
- `--number-to-keep` – if set, old backups beyond this number are removed.
- `--create-directories/--no-create-directories` – automatically create required directories using the configured Kubernetes context (default enabled).

### `restore --location <path>`
Restore backups for the selected collection. Exactly one collection must be filtered.
- `--location` – directory containing shard subdirectories like `shard1`, `shard2`, each with the backup to restore.

## `node`
Work with individual Solr nodes.

### `drain [--node <regex>] [--exclude-node <regex>]`
Remove replicas and stray index directories from nodes that are not part of the selected collections.
- `--node` – regex selecting nodes to drain.
- `--exclude-node` – regex for nodes to leave untouched.

## `kube`
Interact with the Kubernetes cluster that hosts Solr pods.

### `list <type> [--pattern <regex>] [--label <selector>...]`
List resources of the given type in the namespace of the current context.
- `<type>` – one of `deployments`, `statefulsets`, `pods`, `services`, `pvc`, `routes`.
- `--pattern, -p <regex>` – only show resources whose name matches the regex.
- `--label, -l <selector>` – Kubernetes label selector. Can be specified multiple times; matches are unioned.
- Both filters are optional and may be combined.

Every type shows an `Owner` column, rendered as `Kind/name` from the resource's `ownerReferences`. This names
the operator custom resource behind a resource — a Solr statefulset managed by the Solr operator shows
`SolrCloud/<name>`, and its pods show `StatefulSet/<name>`. A resource nothing owns shows `-`. When there are
several owners the controller one is listed first.

The remaining columns depend on the type. Workloads (`deployments`, `statefulsets`) show ready/desired pods and
per-container name, image and CPU/memory/ephemeral-storage requests/limits; `pods` add node, phase, ready
containers and restarts;
`services` show type, cluster IP, ports and selector; `pvc` shows status, capacity, storage class, volume and
access modes; `routes` show host, backing service and TLS termination (OpenShift clusters only). Workloads and
pods with several containers render one line per container inside a single row.

The three resource columns are what the spec *asks for*, not what is in use: an unset request or limit shows `-`,
so a container with no `resources` block at all reads `-/-` across all three. For actual disk consumption on Solr
pods see `kube disk`.

Workloads and pods also show a `PVCs` column, as `claim (size)` and one line per claim. The source differs by
type, because a PVC reaches each one differently:

- `statefulsets` list their `volumeClaimTemplates` with the size the template *requests*. The real claims are
  per-replica (`<template>-<set>-<ordinal>`), so listing them on the statefulset row would mean one line per
  replica; the template is stable regardless of replica count. A claim expanded after creation therefore still
  reads at its original request here — see `list pods` or `list pvc` for actual sizes.
- `deployments` and `pods` list the claims their volumes reference, with the bound capacity, falling back to the
  request when the claim is not bound yet. A claim that is referenced but does not exist shows `(?)`.

Volumes that are not PVCs (config maps, secrets, the projected `kube-api-access-*` volume) are skipped.

```bash
# every statefulset with its images and resource asks
solradm kube list statefulsets

# only Solr pods
solradm kube list pods -p '^solr'
```

### `logs <pattern> [--node] [--container <name>]`
Stream logs from matching pods.
- `<pattern>` – regex to match pod names; with `--node` it matches node names instead.
- `--node` – treat the pattern as a node name and stream logs from pods on that node.
- `--container, -c` – if a pod has multiple containers, limit the stream to the specified one.

### `disk <solr-cloud>`
Show disk usage of `/var/solr` for pods selected by the `solr-cloud` label.
- `<solr-cloud>` – exact value for the pod label `solr-cloud`.
- `--sort-by <used|pct-used>` – sort ascending by absolute used space (`used`, default) or by usage percentage (`pct-used`).

### `suspend (--pattern <regex> | --label <selector>...) [--state-file <file>] [--dry]`
Scale workloads to zero replicas and record their previous state.
- `--pattern, -p` – regular expression matching deployment or statefulset names.
- `--label, -l` – Kubernetes label selector to match deployment/statefulset workloads. Can be specified multiple times.
- Exactly one selector mode must be used: `--pattern` or one or more `--label` options.
- `--state-file` – optional path to write the state JSON (defaults to an application data file).
- `--dry` – save the workload state without scaling replicas down.

### `resume [--state-file <file>]`
Restore workloads that were previously suspended.
- `--state-file` – path to the saved state file. Defaults to the same location used by `suspend`.

## `state`
Export or import the logical state of an entire Solr cluster.

### `export <file>`
Serialize the cluster state to the given file.
- `<file>` – destination path. The format is JSON unless the filename ends in `.yaml` or `.yml`.

### `import <file>`
Read a snapshot and create any missing collections or replicas.
- `<file>` – snapshot file in JSON or YAML format.

## `status`
Summarize replica health across the cluster.

`status` accepts optional filters and output controls.
- `--collection, -c <regex>` – only display collections whose name matches.
- `--replica-state <state>` / `--exclude-replica-state <state>` – only display (or hide) replicas in the given state: `active`, `down`, `recovering`, `recovery_failed`. Repeat the option to match several states.
- `--show <n>` – maximum number of rows to display (default 20).

```bash
# every replica that is not healthy
solradm status --replica-state down --replica-state recovering --replica-state recovery_failed

# same thing, said the other way round
solradm status --exclude-replica-state active --show 50
```

## `zoo`
Work directly with ZooKeeper.

### `edit [path] [--sync-interval <seconds>] [--no-data] [--no-vscode] [--reload]`
Interactively copy a znode subtree to a temporary directory, edit it locally and sync changes back to ZooKeeper.
- `path` – znode path to edit (default `/configs`).
- `--sync-interval, -s` – how often to sync local changes back to ZooKeeper in seconds (default 5).
- `--no-data` – copy only the structure, skipping file contents.
- `--no-vscode` – do not automatically launch VSCode.
- `--reload` – automatically reload collections whose configuration changes.

### `diff <config-regex> [--dir <path>]`
Display rich diffs between local configsets and their counterparts in ZooKeeper.
- `<config-regex>` – regular expression selecting which configuration names to compare.
- `--dir, -d` – optional path to the `configsets` directory to read from; defaults to the configured directory.

### `render [path]`
Render a local Jinja workspace rooted at `<path>`. The command expects `<path>/jinja/templates` and `<path>/jinja/configs`; for each subdirectory under `configs`, it renders matching templates into `<path>/rendered/<subdir>`. If `<path>/jinja/resources` exists, its contents are copied into every rendered configuration directory before the config-specific templates are written.

- `<path>` – optional directory containing the `jinja` subdirectory; if omitted, defaults to the configured configsets directory.

### `upload <paths...> [--znode-path <path>] [--only-used/--all] [--reload] [--exclude <name>] [--skip-confirm]`
Upload local files or directories into ZooKeeper. By default, any input path containing a `jinja` workspace is rendered first; when uploading to `/configs`, only the requested configsets are rendered from `jinja/configs`. Use `--no-render, -r` to skip that step.
- `<paths...>` – one or more files or directories to upload. If omitted defaults to the configsets in the configured directory.
- `--znode-path` – target znode path (default `/configs`).
- `--only-used/--all` – by default only configurations referenced by collections are uploaded; `--all` forces upload of everything.
- `--reload` – reload collections whose configuration was uploaded.
- `--exclude` – repeatable option listing collections to exclude from reloading.
- `--no-render, -r` – skip rendering `jinja` workspaces before uploading.
- `--skip-confirm, -y` – skip the confirmation prompt before uploading.

### `sync [--reload] [--interactive] [--dir <path>] [--no-render]`
Upload configsets used by the selected collections. By default, matching local Jinja workspaces are rendered first; use `--no-render, -r` to skip that step.

- `--dir, -d` – override the default configsets directory used to locate local configs.
- `--reload` – reload the selected collections after syncing.
- `--interactive, -i` – show diff output and require approval before syncing.
- `--no-render, -r` – skip rendering `jinja` workspaces before syncing.

These commands together form a comprehensive toolkit for administering Solr clusters. Combine them with the context system described earlier to automate everyday tasks and share configurations across your team.
