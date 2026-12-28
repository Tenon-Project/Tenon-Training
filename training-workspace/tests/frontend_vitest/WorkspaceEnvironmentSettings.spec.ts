import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import WorkspaceEnvironmentSettings from "../../frontend/WorkspaceEnvironmentSettings.vue";
import {
  GiB,
  newEnvironmentRecipe,
  validateEnvironmentRecipe,
  exactScaledInteger,
  type EnvironmentSnapshot,
} from "../../frontend/types/workspaceEnvironment.ts";

const exchangeWorkspaceSession = vi.hoisted(() => vi.fn(async () => undefined));
vi.mock("../../frontend/composables/workspaceSession.ts", () => ({
  exchangeWorkspaceSession,
}));
const pass = { template: "<div><slot /></div>" };
const stubs = {
  VBtn: {
    props: ["disabled", "loading", "type", "form"],
    emits: ["click"],
    template:
      '<button :disabled="disabled||loading" :type="type||\'button\'" :form="form" @click="$emit(\'click\')"><slot /></button>',
  },
  VDialog: {
    props: ["modelValue"],
    template: '<div v-if="modelValue" role="dialog"><slot /></div>',
  },
  VAlert: pass,
  VCard: pass,
  VCardTitle: pass,
  VCardText: pass,
  VCardActions: pass,
  VContainer: pass,
  VChip: pass,
  VSpacer: pass,
  VProgressLinear: pass,
  VDivider: pass,
  VTabs: { props: ["modelValue"], template: "<div><slot /></div>" },
  VTab: { props: ["value"], template: "<span><slot /></span>" },
  VCombobox: {
    props: ["modelValue", "name", "label"],
    emits: ["update:modelValue"],
    template:
      '<input :name="name" :value="modelValue" @input="$emit(\'update:modelValue\',$event.target.value)" />',
  },
  VTextField: {
    props: ["modelValue", "name", "label"],
    emits: ["update:modelValue"],
    template:
      '<input :name="name" :value="modelValue" @input="$emit(\'update:modelValue\',$event.target.value)" />',
  },
  VTextarea: {
    props: ["modelValue", "name"],
    emits: ["update:modelValue"],
    template:
      '<textarea :name="name" :value="modelValue" @input="$emit(\'update:modelValue\',$event.target.value)" />',
  },
  VSelect: {
    props: ["modelValue", "name"],
    emits: ["update:modelValue"],
    template:
      '<input :name="name" :value="modelValue" @input="$emit(\'update:modelValue\',$event.target.value)" />',
  },
};
const id = "10000000-0000-4000-8000-000000000001",
  attemptId = "20000000-0000-4000-8000-000000000002",
  previewId = "30000000-0000-4000-8000-000000000003",
  runtimeId = "40000000-0000-4000-8000-000000000004";
const digest = "sha256:" + "a".repeat(64),
  hash = "d".repeat(64);
function config() {
  return { ...newEnvironmentRecipe(), architectures: ["x86_64", "arm64"] };
}
function snapshot(): EnvironmentSnapshot {
  return {
    draft_seq: 2,
    draft_hash: hash,
    active_revision_id: id,
    draft: config(),
    history: [],
    targets: [],
    resource_only: false,
    build: null,
  };
}
function mountSettings(
  options: {
    permission?: boolean;
    embedded?: boolean;
    snapshot?: EnvironmentSnapshot;
    get?: ReturnType<typeof vi.fn>;
    post?: ReturnType<typeof vi.fn>;
    put?: ReturnType<typeof vi.fn>;
    delete?: ReturnType<typeof vi.fn>;
  } = {},
) {
  const initial = options.snapshot || snapshot();
  const get =
    options.get ||
    vi.fn(async (path: string) => (path.endsWith("/previews") ? [] : initial));
  const post = options.post || vi.fn(async () => ({ state: "succeeded" }));
  const put =
    options.put ||
    vi.fn(async (_path: string, payload: unknown) => ({
      ...initial,
      draft: payload,
      draft_seq: 3,
      draft_hash: "b".repeat(64),
    }));
  const remove = options.delete || vi.fn(async () => ({}));
  const hasPermission = vi.fn(() => options.permission !== false);
  const wrapper = mount(WorkspaceEnvironmentSettings, {
    props: { embedded: options.embedded },
    attachTo: document.body,
    global: {
      provide: {
        httpClient: { get, post, put, delete: remove },
        pluginFrontendHost: { hasPermission, notify: vi.fn() },
      },
      stubs,
    },
  });
  return { wrapper, get, post, put, remove, hasPermission };
}
function button(
  wrapper: ReturnType<typeof mountSettings>["wrapper"],
  label: string,
) {
  return wrapper.findAll("button").find((b) => b.text().trim() === label)!;
}
let unmounts: Array<() => void> = [];
beforeEach(() => {
  exchangeWorkspaceSession.mockReset();
  exchangeWorkspaceSession.mockResolvedValue(undefined);
  document.body.innerHTML = "";
});
afterEach(() => {
  for (const f of unmounts) f();
  unmounts = [];
  vi.restoreAllMocks();
  vi.useRealTimers();
  document.body.innerHTML = "";
});
function track<T extends ReturnType<typeof mountSettings>>(m: T): T {
  unmounts.push(() => m.wrapper.unmount());
  return m;
}

describe("WorkspaceEnvironmentSettings", () => {
  it("keeps the embedded settings toolbar free of duplicate headings and explanations", async () => {
    const { wrapper } = track(mountSettings({ embedded: true }));
    await flushPromises();
    expect(wrapper.find("header h1").exists()).toBe(false);
    expect(wrapper.find("header p").exists()).toBe(false);
    expect(wrapper.text()).not.toContain("资源变更对所有架构");
    expect(wrapper.text()).not.toContain("保留最近三次");
    expect(wrapper.find("input[name=cpu]").exists()).toBe(true);
  });
  it("does not request environment data without the dedicated permission", async () => {
    const { get, wrapper, hasPermission } = track(
      mountSettings({ permission: false }),
    );
    await flushPromises();
    expect(hasPermission).toHaveBeenCalledWith(
      "plugin.training-workspace.workspace.environment.manage",
    );
    expect(get).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("仅系统管理员");
  });
  it("saves a validated draft using optimistic concurrency and bytes/millicores", async () => {
    const { wrapper, put, post } = track(mountSettings());
    await flushPromises();
    await wrapper.find("input[name=cpu]").setValue("2.5");
    await wrapper.find("input[name=memory]").setValue("6");
    await wrapper.find("form").trigger("submit");
    await flushPromises();
    expect(put).toHaveBeenCalledWith(
      expect.stringMatching(/environment\/draft$/),
      expect.objectContaining({
        resources: expect.objectContaining({
          cpu_millicores: 2500,
          memory_bytes: 6 * GiB,
        }),
      }),
      { headers: { "If-Match": '"2"' } },
    );
    expect(post).not.toHaveBeenCalled();
  });
  it("rejects invalid config locally without leaking backend details", async () => {
    const { wrapper, put } = track(mountSettings());
    await flushPromises();
    await wrapper.find("input[name=code_server]").setValue("latest; sh");
    await wrapper.find("form").trigger("submit");
    await flushPromises();
    expect(put).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("请输入有效的 code-server 版本");
  });
  it("keeps local draft changes and detects another admin changing the server version while polling", async () => {
    vi.useFakeTimers();
    const s = snapshot();
    s.build = { id, draft_hash: hash, state: "running", attempts: [] };
    const get = vi.fn(async (p: string) => (p.endsWith("/previews") ? [] : s));
    const { wrapper } = track(mountSettings({ get }));
    await flushPromises();
    await wrapper.find("input[name=code_server]").setValue("4.151.1");
    s.draft_seq = 3;
    s.draft_hash = "e".repeat(64);
    await vi.advanceTimersByTimeAsync(2600);
    await flushPromises();
    expect(
      (wrapper.find("input[name=code_server]").element as HTMLInputElement)
        .value,
    ).toBe("4.151.1");
    expect(wrapper.text()).toContain("服务器上的草稿已变更");
    expect(button(wrapper, "构建环境").attributes("disabled")).toBeDefined();
  });
  it("requires explicit partial confirmation, preserves architecture mapping, and tracks the guarded action", async () => {
    const s = snapshot();
    s.build = {
      id,
      draft_hash: hash,
      state: "partial",
      attempts: [
        {
          id: attemptId,
          arch: "x86_64",
          state: "succeeded",
          attempt: 1,
          digest,
        },
        { id: runtimeId, arch: "arm64", state: "failed", attempt: 1 },
      ],
    };
    const get = vi.fn(async (p: string) =>
      p.endsWith("/previews")
        ? []
        : p.includes("/requests/")
          ? { state: "challenged" }
          : s,
    );
    const post = vi.fn(async () => ({ state: "challenged" }));
    const { wrapper } = track(mountSettings({ get, post }));
    await flushPromises();
    await button(wrapper, "应用环境").trigger("click");
    expect(post).not.toHaveBeenCalled();
    expect(button(wrapper, "确认").attributes("disabled")).toBeDefined();
    await wrapper.find("[role=dialog] input").setValue(true);
    await button(wrapper, "确认").trigger("click");
    await flushPromises();
    const payload = post.mock.calls[0][1] as unknown as Record<string, unknown>;
    expect(payload).toMatchObject({
      action: "apply",
      options: { build_id: id, accepted: ["x86_64"], confirm_partial: true },
      draft_hash: hash,
      base_revision_id: id,
    });
    expect(post.mock.calls[0][2]).toEqual({
      headers: { "Idempotency-Key": payload.request_id },
    });
    expect(get).toHaveBeenCalledWith(
      expect.stringContaining(`/requests/${payload.request_id}`),
      expect.anything(),
    );
    expect(wrapper.text()).toContain("正在等待安全审批");
  });
  it("requires one explicit legacy candidate per ambiguous architecture and uses the selection hash", async () => {
    const s = snapshot();
    s.active_revision_id = null;
    s.draft = null;
    s.draft_hash = "";
    s.legacy_migration = {
      state: "choose",
      selection_hash: "e".repeat(64),
      message: null,
      candidates: [
        {
          arch: "x86_64",
          artifacts: [
            {
              artifact_id: attemptId,
              name: "code-server",
              version: 2,
              image_digest: digest,
            },
            {
              artifact_id: runtimeId,
              name: "code-server",
              version: 3,
              image_digest: "sha256:" + "b".repeat(64),
            },
          ],
        },
        {
          arch: "arm64",
          artifacts: [
            {
              artifact_id: id,
              name: "code-server",
              version: 1,
              image_digest: digest,
            },
          ],
        },
      ],
    };
    const { wrapper, post } = track(mountSettings({ snapshot: s }));
    await flushPromises();
    expect(button(wrapper, "构建环境").attributes("disabled")).toBeDefined();
    expect(
      button(wrapper, "确认并导入旧版映射").attributes("disabled"),
    ).toBeDefined();
    expect(wrapper.text()).toContain("选择原可信工作区镜像");
    await wrapper
      .find(`input[name=legacy_x86_64][value="${runtimeId}"]`)
      .setValue(true);
    expect(
      button(wrapper, "确认并导入旧版映射").attributes("disabled"),
    ).toBeUndefined();
    await button(wrapper, "确认并导入旧版映射").trigger("click");
    expect(wrapper.find("[role=dialog]").text()).toContain("code-server v3");
    expect(post).not.toHaveBeenCalled();
    await button(wrapper, "确认").trigger("click");
    await flushPromises();
    expect(post).toHaveBeenCalledWith(
      expect.stringMatching(/environment\/changes$/),
      expect.objectContaining({
        action: "legacy_import",
        draft_hash: "e".repeat(64),
        base_revision_id: null,
        options: { targets: { arm64: id, x86_64: runtimeId } },
      }),
      expect.anything(),
    );
  });
  it("shows an actionable blocked migration without any import/build action", async () => {
    const s = snapshot();
    s.active_revision_id = null;
    s.legacy_migration = {
      state: "blocked",
      selection_hash: null,
      candidates: [],
      message: "现有启用镜像缺少有效验证记录",
    };
    const { wrapper, post } = track(mountSettings({ snapshot: s }));
    await flushPromises();
    expect(wrapper.text()).toContain("旧版镜像无法安全迁移");
    expect(wrapper.text()).toContain("现有启用镜像缺少有效验证记录");
    expect(button(wrapper, "构建环境").attributes("disabled")).toBeDefined();
    expect(button(wrapper, "确认并导入旧版映射")).toBeUndefined();
    expect(post).not.toHaveBeenCalled();
  });
  it("auto-refreshes a ready migration and preserves an unsaved draft while importing baseline", async () => {
    vi.useFakeTimers();
    const s = snapshot();
    s.active_revision_id = null;
    s.draft = null;
    s.draft_seq = 0;
    s.draft_hash = "";
    s.legacy_migration = {
      state: "ready",
      selection_hash: "e".repeat(64),
      candidates: [
        {
          arch: "x86_64",
          artifacts: [
            {
              artifact_id: id,
              name: "code-server",
              version: 1,
              image_digest: digest,
            },
          ],
        },
      ],
      message: null,
    };
    const get = vi.fn(async (p: string) => (p.endsWith("/previews") ? [] : s));
    const { wrapper } = track(mountSettings({ get }));
    await flushPromises();
    expect(wrapper.text()).toContain("正在登记已验证的旧版镜像");
    await wrapper.find("input[name=code_server]").setValue("4.151.1");
    s.active_revision_id = id;
    s.active_recipe_hash = null;
    s.draft_hash = hash;
    s.legacy_migration = {
      state: "none",
      selection_hash: null,
      candidates: [],
      message: null,
    };
    await vi.advanceTimersByTimeAsync(2600);
    await flushPromises();
    expect(
      (wrapper.find("input[name=code_server]").element as HTMLInputElement)
        .value,
    ).toBe("4.151.1");
    expect(wrapper.text()).not.toContain("服务器上的草稿已变更");
    expect(wrapper.text()).not.toContain("旧镜像的软件配方未知");
  });
  it("loads read-only exact revision configuration, packages, scripts and architecture source", async () => {
    const s = snapshot();
    s.history = [
      {
        id,
        seq: 2,
        kind: "import",
        code_server: null,
        resources: config().resources,
        applied_at: "2026-12-22T00:00:00Z",
      },
      {
        id: attemptId,
        seq: 1,
        kind: "apply",
        code_server: "4.150.0",
        resources: config().resources,
        applied_at: "2026-12-21T00:00:00Z",
      },
    ];
    const detail = {
      id: attemptId,
      seq: 1,
      kind: "apply",
      config: {
        ...config(),
        packages: [{ kind: "pip", name: "numpy", version: "2.2.6" }],
        scripts: {
          build: "<script>unsafe</script>",
          startup: "echo startup",
          timeout_seconds: 15,
        },
      },
      config_hash: hash,
      active_revision_id: id,
      targets: [
        {
          arch: "arm64",
          artifact_id: runtimeId,
          source_revision_id: attemptId,
          source_revision_seq: 1,
          source_code_server: "4.149.0",
          image_digest: digest,
        },
      ],
    };
    const get = vi.fn(async (p: string) =>
      p.endsWith("/previews") ? [] : p.includes("/revisions/") ? detail : s,
    );
    const { wrapper, post } = track(mountSettings({ get }));
    await flushPromises();
    await wrapper.find('button[aria-label="查看 v1 配置"]').trigger("click");
    await flushPromises();
    const modal = wrapper.find("[role=dialog]");
    expect(modal.text()).toContain("numpy");
    expect(modal.text()).toContain("code-server 4.149.0");
    expect(modal.text()).toContain(digest);
    expect(modal.text()).toContain("<script>unsafe</script>");
    expect(modal.find("script").exists()).toBe(false);
    expect(get).toHaveBeenCalledWith(
      expect.stringContaining(`/revisions/${attemptId}`),
      expect.anything(),
    );
    expect(post).not.toHaveBeenCalled();
    await button(wrapper, "关闭详情").trigger("click");
    expect(wrapper.find("[role=dialog]").exists()).toBe(false);
  });
  it("allows guarded rollback from an imported unknown recipe without saved draft and reloads canonical result", async () => {
    const s = snapshot();
    s.draft = null;
    s.active_revision_id = id;
    s.active_recipe_hash = null;
    s.history = [
      {
        id,
        seq: 2,
        kind: "rollback",
        code_server: null,
        resources: config().resources,
        applied_at: "2026-12-22T00:00:00Z",
      },
      {
        id: attemptId,
        seq: 1,
        kind: "apply",
        code_server: "4.150.0",
        resources: config().resources,
        applied_at: "2026-12-21T00:00:00Z",
      },
    ];
    const get = vi.fn(async (p: string) => (p.endsWith("/previews") ? [] : s));
    const post = vi.fn(async () => {
      s.draft = { ...config(), code_server: "4.149.0" };
      s.draft_seq++;
      s.active_revision_id = runtimeId;
      s.draft_hash = "b".repeat(64);
      s.active_recipe_hash = "a".repeat(64);
      return { state: "succeeded" };
    });
    const { wrapper } = track(mountSettings({ get, post }));
    await flushPromises();
    await wrapper.find("input[name=code_server]").setValue("4.151.0");
    expect(button(wrapper, "回滚").attributes("disabled")).toBeUndefined();
    await button(wrapper, "回滚").trigger("click");
    expect(wrapper.find("[role=dialog]").text()).toContain("尚未保存的本地修改");
    expect(post).not.toHaveBeenCalled();
    await button(wrapper, "确认").trigger("click");
    await flushPromises();
    expect(post).toHaveBeenCalledWith(
      expect.stringMatching(/environment\/changes$/),
      expect.objectContaining({
        action: "rollback",
        draft_hash: hash,
        base_revision_id: id,
        options: { target_id: attemptId },
      }),
      expect.anything(),
    );
    expect(
      (wrapper.find("input[name=code_server]").element as HTMLInputElement)
        .value,
    ).toBe("4.149.0");
    expect(wrapper.text()).not.toContain("服务器上的草稿已变更");
  });
  it("keeps a lost response bound to the original idempotency ID", async () => {
    const post = vi
      .fn()
      .mockRejectedValueOnce({ response: { status: 502 } })
      .mockResolvedValueOnce({ state: "succeeded" });
    const s = snapshot();
    const get = vi.fn(async (path: string) => {
      if (path.includes("/requests/")) throw { response: { status: 404 } };
      if (path.endsWith("/previews")) return [];
      return s;
    });
    const { wrapper } = track(mountSettings({ get, post }));
    await flushPromises();
    await button(wrapper, "构建环境").trigger("click");
    await button(wrapper, "确认").trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("暂时无法核实操作结果");
    expect(button(wrapper, "构建环境").attributes("disabled")).toBeDefined();
    await button(wrapper, "重试原请求").trigger("click");
    await flushPromises();
    expect(post).toHaveBeenCalledTimes(2);
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
  });
  it("permits compatible build results after resource-only changes via server match", async () => {
    const s = snapshot();
    s.build = {
      id,
      draft_hash: "a".repeat(64),
      applies_to_draft: true,
      state: "succeeded",
      attempts: [
        { id: attemptId, arch: "x86_64", state: "succeeded", attempt: 1 },
      ],
    };
    const { wrapper, post } = track(mountSettings({ snapshot: s }));
    await flushPromises();
    expect(button(wrapper, "应用环境").attributes("disabled")).toBeUndefined();
    await button(wrapper, "应用环境").trigger("click");
    await button(wrapper, "确认").trigger("click");
    await flushPromises();
    expect(post).toHaveBeenCalledWith(
      expect.stringMatching(/environment\/changes$/),
      expect.objectContaining({
        draft_hash: hash,
        options: { build_id: id, accepted: ["x86_64"], confirm_partial: false },
      }),
      expect.anything(),
    );
  });
  it("loads incremental per-attempt logs as text and does not render untrusted HTML", async () => {
    vi.useFakeTimers();
    const s = snapshot();
    s.build = {
      id,
      draft_hash: hash,
      state: "running",
      attempts: [
        { id: attemptId, arch: "x86_64", state: "building", attempt: 2 },
      ],
    };
    const get = vi.fn(async (p: string, o?: { params: { cursor: number } }) =>
      p.endsWith("/previews")
        ? []
        : p.endsWith("/logs")
          ? o?.params.cursor === 0
            ? {
                next_cursor: 1,
                lines: ["<img src=x onerror=alert(1)>"],
                done: false,
              }
            : { next_cursor: 2, lines: ["done"], done: true }
          : s,
    );
    const { wrapper } = track(mountSettings({ get }));
    await flushPromises();
    await button(wrapper, "查看日志").trigger("click");
    await flushPromises();
    expect(wrapper.find("pre").text()).toContain("<img src=x");
    expect(wrapper.find("pre img").exists()).toBe(false);
    await vi.advanceTimersByTimeAsync(2600);
    await flushPromises();
    expect(wrapper.find("pre").text()).toContain("done");
    expect(get).toHaveBeenCalledWith(
      expect.stringMatching(/\/logs$/),
      expect.objectContaining({
        params: { arch: "x86_64", attempt: 2, cursor: 1 },
      }),
    );
  });
  it("creates an isolated preview, opens a runtime-ID-bound ticket, and ends only that preview", async () => {
    const s = snapshot();
    s.build = {
      id,
      draft_hash: hash,
      state: "succeeded",
      attempts: [
        { id: attemptId, arch: "x86_64", state: "succeeded", attempt: 1 },
      ],
    };
    let list: unknown[] = [];
    const preview = {
      id: previewId,
      attempt_id: attemptId,
      state: "running",
      arch: "x86_64",
      expires_at: "2027-01-01T00:00:00Z",
    };
    const ticket = {
      ticket: "wrt2.test",
      workspace_id: runtimeId,
      expires_at: 4_100_000_000,
      session_exchange_url: "https://ws.example/test",
      ide_url: "https://ws.example/",
    };
    const get = vi.fn(async (p: string) =>
      p.endsWith("/previews") ? list : s,
    );
    const post = vi.fn(async (p: string) =>
      p.endsWith("/ticket") ? ticket : ((list = [preview]), preview),
    );
    const remove = vi.fn(async () => {
      list = [];
      return {};
    });
    vi.spyOn(window, "open").mockReturnValue(null);
    const { wrapper } = track(mountSettings({ get, post, delete: remove }));
    await flushPromises();
    await button(wrapper, "测试环境").trigger("click");
    await flushPromises();
    expect(post).toHaveBeenCalledWith(
      expect.stringMatching(/\/previews$/),
      expect.objectContaining({
        attempt_id: attemptId,
        request_id: expect.any(String),
      }),
    );
    await button(wrapper, "打开测试环境").trigger("click");
    await flushPromises();
    expect(exchangeWorkspaceSession).toHaveBeenCalledWith(
      runtimeId,
      ticket,
      document,
    );
    await button(wrapper, "结束测试").trigger("click");
    await flushPromises();
    expect(remove).toHaveBeenCalledWith(
      expect.stringMatching(new RegExp(`/previews/${previewId}$`)),
    );
  });
  it("rejects fractional millicores instead of rounding and mirrors runtime resource bounds", async () => {
    expect(exactScaledInteger("1.001", 1000)).toBe(1001);
    expect(exactScaledInteger("0.1", 1000)).toBe(100);
    expect(exactScaledInteger("1.0001", 1000)).toBeNaN();
    expect(exactScaledInteger("0.0625", GiB)).toBe(64 * 1024 ** 2);
    expect(exactScaledInteger("0.1", GiB)).toBeNaN();
    const cfg = config();
    cfg.resources.cpu_millicores = 99;
    expect(validateEnvironmentRecipe(cfg)).toBe("resourcesInvalid");
    cfg.resources.cpu_millicores = 256001;
    expect(validateEnvironmentRecipe(cfg)).toBe("resourcesInvalid");
    cfg.resources.cpu_millicores = 100;
    cfg.resources.memory_bytes = 127 * 1024 ** 2;
    expect(validateEnvironmentRecipe(cfg)).toBe("resourcesInvalid");
    cfg.resources.memory_bytes = 128 * 1024 ** 2;
    cfg.resources.disk_bytes = 64 * 1024 ** 2;
    expect(validateEnvironmentRecipe(cfg)).toBeNull();
    cfg.resources.disk_bytes = 10 * 1024 ** 4 + 4096;
    expect(validateEnvironmentRecipe(cfg)).toBe("resourcesInvalid");
    const { wrapper, put } = track(mountSettings());
    await flushPromises();
    await wrapper.find("input[name=cpu]").setValue("1.0001");
    await wrapper.find("form").trigger("submit");
    await flushPromises();
    expect(put).not.toHaveBeenCalled();
  });
  it("validates aligned quotas, nonduplicated pip packages and script limits", () => {
    const cfg = config();
    expect(validateEnvironmentRecipe(cfg)).toBeNull();
    cfg.resources.disk_bytes = 4097;
    expect(validateEnvironmentRecipe(cfg)).toBe("resourcesInvalid");
    cfg.resources.disk_bytes = GiB;
    cfg.packages = [
      { kind: "pip", name: "foo_bar", version: null },
      { kind: "pip", name: "Foo-Bar", version: null },
    ];
    expect(validateEnvironmentRecipe(cfg)).toBe("packagesDuplicate");
  });
});


it("accepts Ubuntu epoch pins only for system packages", () => {
  const cfg = config();
  cfg.packages = [{ kind: "system", name: "libstdc++6", version: "1:2.43.0-1ubuntu7.3+build~noble" }];
  expect(validateEnvironmentRecipe(cfg)).toBeNull();
  for (const pin of ["1:-unsafe", "1:2:3", "1:2/../foo", "1:2=3", "1:2 ", "1:" + "2".repeat(127)]) {
    cfg.packages[0].version = pin;
    expect(validateEnvironmentRecipe(cfg)).toBe("packagesInvalid");
  }
  cfg.packages = [{ kind: "pip", name: "numpy", version: "1:2.0" }];
  expect(validateEnvironmentRecipe(cfg)).toBe("packagesInvalid");
});
