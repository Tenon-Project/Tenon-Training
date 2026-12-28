export const ENV_ARCHITECTURES = ["x86_64", "arm64", "loongarch64"] as const;
export const ENV_PACKAGE_KINDS = ["system", "pip", "npm", "extension"] as const;
export const GiB = 1024 ** 3;

export interface EnvironmentResources {
  cpu_millicores: number;
  memory_bytes: number;
  disk_bytes: number;
  idle_timeout_seconds: number;
}
export interface EnvironmentRecipe {
  code_server: string;
  architectures: string[];
  packages: Array<{ kind: string; name: string; version: string | null }>;
  scripts: { build: string; startup: string; timeout_seconds: number };
  resources: EnvironmentResources;
}
export interface EnvironmentRevision {
  id: string;
  seq: number;
  kind: string;
  code_server: string | null;
  resources: EnvironmentResources;
  applied_at: string;
}
export interface EnvironmentBuildAttempt {
  id: string;
  arch: string;
  state: string;
  attempt: number;
  error?: string | null;
  digest?: string | null;
  stage?: string | null;
  log_cursor?: number;
}
export interface EnvironmentBuild {
  id: string;
  draft_hash: string;
  applies_to_draft?: boolean;
  state: string;
  attempts: EnvironmentBuildAttempt[];
}
export interface EnvironmentTarget {
  arch: string;
  artifact_id: string;
  source_revision_id: string;
  source_revision_seq?: number | null;
  source_code_server?: string | null;
  image_digest?: string | null;
}
export interface EnvironmentDraft {
  draft_seq: number;
  draft_hash: string;
  active_revision_id: string | null;
  draft: EnvironmentRecipe | null;
}
export interface LegacyEnvironmentArtifact {
  artifact_id: string;
  name: string;
  version: number;
  image_digest: string;
}
export interface LegacyEnvironmentMigration {
  state: "none" | "ready" | "blocked" | "choose";
  selection_hash: string | null;
  candidates: Array<{ arch: string; artifacts: LegacyEnvironmentArtifact[] }>;
  message: string | null;
}
export interface EnvironmentSnapshot extends EnvironmentDraft {
  history: EnvironmentRevision[];
  build: EnvironmentBuild | null;
  targets?: EnvironmentTarget[];
  active_recipe_hash?: string | null;
  resource_only?: boolean;
  legacy_migration?: LegacyEnvironmentMigration;
}
export interface EnvironmentRevisionDetail {
  id: string;
  seq: number;
  kind: string;
  config: Omit<EnvironmentRecipe, "code_server" | "packages" | "scripts"> & {
    code_server: string | null;
    packages: EnvironmentRecipe["packages"] | null;
    scripts: EnvironmentRecipe["scripts"] | null;
  };
  config_hash: string;
  active_revision_id: string | null;
  targets: EnvironmentTarget[];
}
export interface EnvironmentPreview {
  id: string;
  attempt_id: string;
  arch?: string;
  state: string;
  expires_at: string | number;
  error?: string | null;
}
export interface EnvironmentChange {
  action: "build" | "apply" | "retry" | "rollback" | "legacy_import";
  options: Record<string, unknown>;
  request_id: string;
  draft_hash: string;
  base_revision_id: string | null;
}
export interface EnvironmentRequestStatus {
  status?: string;
  state?: string;
  outcome?: string;
  guard_id?: string;
  request_id?: string;
  error_code?: string | null;
}
export interface EnvironmentLogChunk {
  next_cursor: number;
  lines: string[];
  done: boolean;
}

export const isEnvironmentBuildActive = (
  build: EnvironmentBuild | null,
): boolean =>
  !!build &&
  !["partial", "failed", "succeeded", "cancelled"].includes(build.state);

export function newEnvironmentRecipe(): EnvironmentRecipe {
  return {
    code_server: "4.150.0",
    architectures: [],
    packages: [],
    scripts: { build: "", startup: "", timeout_seconds: 60 },
    resources: {
      cpu_millicores: 2000,
      memory_bytes: 4 * GiB,
      disk_bytes: 20 * GiB,
      idle_timeout_seconds: 1800,
    },
  };
}

/** Exact decimal scaling, without silently rounding a user's resource input. */
export function exactScaledInteger(
  value: string | number,
  scale: number,
  original?: number,
): number {
  if (
    typeof value === "number" &&
    original !== undefined &&
    value === original / scale
  )
    return original;
  const text = String(value).trim();
  if (text.length > 45 || !/^\d+(?:\.\d*)?$|^\.\d+$/.test(text))
    return Number.NaN;
  const [whole = "", fraction = ""] = text.split(".");
  const denominator = 10n ** BigInt(fraction.length);
  const numerator = BigInt((whole || "0") + fraction) * BigInt(scale);
  if (numerator % denominator !== 0n) return Number.NaN;
  const result = Number(numerator / denominator);
  return Number.isSafeInteger(result) ? result : Number.NaN;
}

/** Keep serialization aligned to the backend's strict integer and package schemas. */
export function validateEnvironmentRecipe(
  recipe: EnvironmentRecipe,
): string | null {
  if (!/^\d{1,6}(?:\.\d{1,6}){2}$/.test(recipe.code_server))
    return "versionInvalid";
  if (
    !recipe.architectures.length ||
    recipe.architectures.some(
      (a) => !(ENV_ARCHITECTURES as readonly string[]).includes(a),
    ) ||
    new Set(recipe.architectures).size !== recipe.architectures.length
  )
    return "architecturesInvalid";
  const r = recipe.resources;
  if (
    ![
      r.cpu_millicores,
      r.memory_bytes,
      r.disk_bytes,
      r.idle_timeout_seconds,
    ].every(Number.isSafeInteger) ||
    r.cpu_millicores < 100 ||
    r.cpu_millicores > 256_000 ||
    r.memory_bytes < 128 * 1024 ** 2 ||
    r.disk_bytes < 64 * 1024 ** 2 ||
    r.disk_bytes > 10 * 1024 ** 4 ||
    r.disk_bytes % 4096 ||
    r.idle_timeout_seconds < 60 ||
    r.idle_timeout_seconds > 86400
  )
    return "resourcesInvalid";
  const { build, startup, timeout_seconds } = recipe.scripts;
  if (
    !Number.isSafeInteger(timeout_seconds) ||
    timeout_seconds < 1 ||
    timeout_seconds > 3600 ||
    [build, startup].some(
      (script) =>
        script.includes("\0") ||
        new TextEncoder().encode(script).length > 65_536,
    )
  )
    return "scriptsInvalid";
  if (recipe.packages.length > 512) return "packagesInvalid";
  const seen = new Set<string>();
  for (const pkg of recipe.packages) {
    const pattern =
      pkg.kind === "npm"
        ? /^(?:@[a-z0-9][a-z0-9_.-]*\/)?[A-Za-z0-9][A-Za-z0-9_.+\-]*$/
        : pkg.kind === "extension"
          ? /^[A-Za-z0-9][A-Za-z0-9-]*\.[A-Za-z0-9][A-Za-z0-9_-]*$/
          : /^[A-Za-z0-9][A-Za-z0-9_.+\-]*$/;
    if (
      !(ENV_PACKAGE_KINDS as readonly string[]).includes(pkg.kind) ||
      pkg.name.length > 214 ||
      !pattern.test(pkg.name) ||
      (pkg.version !== null &&
        (pkg.version.length > 128 ||
          !(pkg.kind === "system"
            ? /^(?:[0-9]+:[0-9][0-9A-Za-z_.+~\-]*|[0-9A-Za-z][0-9A-Za-z_.+~\-]*)$/
            : /^[0-9A-Za-z][0-9A-Za-z_.+~\-]*$/
          ).test(pkg.version)))
    )
      return "packagesInvalid";
    const name =
      pkg.kind === "pip"
        ? pkg.name.toLowerCase().replace(/[-_.]+/g, "-")
        : pkg.name.toLowerCase();
    const key = `${pkg.kind}:${name}`;
    if (seen.has(key)) return "packagesDuplicate";
    seen.add(key);
  }
  return null;
}
