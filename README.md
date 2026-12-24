# claude-config

当前版本 **0.14.0**：管理独立 Agent/App Profiles、固定资源及经过检查的本机配置部署。支持全局状态看板（`status`）、一键同步（`sync` / `sync --pull`）、配置仓库同步（`data status/pull/publish`）、多 Profile 对比协同（`profiles matrix/diff/copy-item`）、交互式冲突解决（`resolve`）、一键基线同步（`baseline`）、受控存储治理（`gc` / `doctor --storage`）、滞留记录审计（`residuals`）、按路径增量稀疏检出（`--no-cone` sparse checkout）、命令行自升级（`self-update`）、[统一插件管理入口](references/plugin-management.md) 与 [按范围同步](references/scoped-deployment.md)。

Claudespace 托管资源正文；Profile 选择配置和资源运行参数；Machine 提供本机绑定。同步结果与会话生效分开报告；部署一致性诊断、技能交接与显式退役沿用[现有规则](references/deployment-consistency.md)。

## 安装

支持 macOS 和 Linux；原生 Windows 执行器尚不支持。macOS App 适配不自动适用于 Linux。
先安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)，然后从明确版本的 [GitHub Release](https://github.com/LKCY23/claude-config/releases) 取得 wheel、`constraints.txt` 和 `install.sh`。使用已登录的 GitHub CLI 下载 0.14.0：

```sh
gh release download v0.14.0 --repo LKCY23/claude-config --dir ./claude-config-v0.14.0 \
  --pattern '*.whl' --pattern constraints.txt --pattern install.sh
bash ./claude-config-v0.14.0/install.sh ./claude-config-v0.14.0/claude_config-0.14.0-py3-none-any.whl
claude-config --version
```

已安装后，后续版本升级也可直接使用：`claude-config self-update`（默认仅检查新版本，追加 `--yes` 或交互确认后下载并执行 `install.sh`）。

安装器使用 uv 管理的 Python 3.11 和独立工具环境。命令目录未进入 PATH 时，运行 `uv tool update-shell`，然后在已有 tmux 窗格重新加载 shell。
版本 tag 的 macOS/Linux、Python 3.11/3.12 检查全部通过后，CI 才发布固定安装附件；不发布到 PyPI。已安装版本以 `claude-config --version` 为准。

事务日志、混合插件恢复、进度和运行依赖说明见[执行与恢复](references/execution-recovery.md)。

## 日常使用

建议优先使用高层工作流，再按需进入单端细粒度操作：

```sh
claude-config status                                    # 只读全局看板：配置仓库、基线缓存 + 所有端同步与冲突状态
claude-config sync                                      # 一键对齐基线并同步就绪的 Agent/App（加 --pull 先安全拉取仓库）
claude-config data status                               # 只读检查配置数据仓库 Git 状态与本地声明校验
claude-config data publish                              # 校验本地改动并预览或提交/推送（支持 --pr）
claude-config profiles matrix                           # 跨 Profile / 跨机器总览矩阵；diff 与 copy-item 支持显式对比与复制
claude-config plugin upgrade <plugin> --agent <agent> --local-only  # 仅本机临时钉死；--promote 写入锁；unlock 回归 catalog
claude-config resolve --agent codex                     # 引导式解决冲突（支持 --choose POINTER=ACTION 非交互）
claude-config report last                               # 查看最近保存的报告（终端交互树，支持 --format json/text）
claude-config doctor --storage --no-save                # 只读盘点 .state 各类存储体积与超 30 天未动目录
claude-config gc --only reports --compress-reports      # 默认只读预览；按 --only reports|runs|sources|baselines|trash 分步预览后 --write --expect-plan-id 执行
```

单端预览、按范围同步与健康诊断：

```sh
claude-config plan --agent codex
claude-config validate --agent claude-code
claude-config plan --app codex-app
claude-config apply --agent codex --plan-id "<前缀8-12位或完整plan-id>"
claude-config plan --agent codex --format text --verbose
claude-config plan --agent codex --format json
claude-config doctor --resources --processes --format text
claude-config doctor --resources --no-save --format json
```

按设置字段、资源组或单项资源同步，见[按范围同步](references/scoped-deployment.md)。局部 `apply` 使用与预览相同的选择器及 `--plan-id`（`--expect-plan-id` 别名）。

默认读取 `~/.claude-config-tool/machine.yaml`；`--machine` 可以显式覆盖，不搜索当前工作目录。

跨设备的 Profile 选择保存在配置仓库 `machines/<machine_id>.yaml`；本机 Machine 通过 `profile_selection` 显式引用，只保留路径与依赖。`init --profile-selection machines/<machine_id>.yaml` 预览接管当前选择，`--write --plan-id <ID>` 执行；Git 拉取不会自动 apply。格式、切换与恢复见 [机器绑定规范](references/machine-profile-bindings.md)。
数据默认 `~/claude-config-data`，报告和私有恢复日志默认 `<config_dir>/.state/`。
默认以紧凑简洁文本输出；`--verbose` 展开完整保留项；`--format tui` 或 `claude-config report` 打开交互树。配置操作保存完整 JSON；`doctor --no-save` 可仅输出诊断。见 [返回协议](references/report-contract.md)。

## 获取并采用资源基线

日常使用建议直接运行统一 `baseline` 工作流，自动检查声明与本地缓存差异并串联拉取与采用：

```sh
claude-config baseline status                           # 只读检查 catalogs.yaml 与本地缓存是否对齐
claude-config baseline sync --write                     # 一键拉取并更新 machine.yaml catalog_roots 指向
claude-config baseline adopt <40位SHA或baseline-SHA>    # 一步切换并采用指定的发布基线
```

需要分步或底层排查时，仍可使用显式两步命令（`fetch-baseline` 现在可省略 `--agent`，默认选用第一个已绑定 Agent，并支持 `--git-transport gh-https|ssh`）：

```sh
claude-config fetch-baseline --catalog claudespace-candidates --release baseline-<完整40位SHA>
```

获取只准备正式发布记录与明确选择的固定来源，返回下一步采用命令；普通配置检查不联网更新。更换仓库或目录需精确来源映射，私有历史来源继续保持私有。详见[基线获取、采用与恢复](references/baseline-distribution.md)。

## 初始化与迁移

```sh
claude-config init --config-dir ~/claude-config-data --format text
claude-config init --config-dir ~/claude-config-data --write --plan-id "<preview-id>"
claude-config doctor --format text
```

空白初始化不猜测客户端、Profile、登录或供应商。可用 `--from-machine /path/to/reviewed-machine.yaml` 导入已准备的绑定。
`--skill codex=/absolute/.agents/skills/claude-config/SKILL.md` 为明确选择的已绑定 Agent 安装入口。
既有脚本安装通过 `init --retire-script-install` 核对旧清单后退役；全部外部 Skill 必须用 `--skill` 明确列出。
`init` 默认预览，`--write` 执行。`init --run <run-id>` 预览初始化恢复，使用同一 Machine、config-dir（如有）和 Skill 目标；加 `--write` 执行。

详见 [CLI 打包、分发与迁移](references/cli-packaging-and-distribution.md)、[命令参考](references/new-agent-profile.md)、[多客户端切换](references/framework-cutover.md)。

## 升级、卸载与恢复

安装新版 wheel：再次运行其配套 `install.sh`。恢复旧工具版本：安装之前的 wheel；不自动恢复 Profile 或原生配置。
`uv tool uninstall claude-config` 只卸载程序环境及命令，保留 Machine、数据、报告和已部署配置。
不要在配置执行过程中升级工具。仅升级工具不要求退出 Claude Desktop 或 Codex App；原生配置写入仍按现有生命周期检查执行。

## 开发

```sh
uv venv --python 3.11
uv pip install -e . -c constraints.txt
uv build
PYTHONPATH=src python -m unittest discover -s tests
```

阶段性开发记录与历史候选说明归档在[开发与候选记录](docs/dev-log.md)。

Codex Cloud 环境选择 Python 3.11 或更新版本，在 **Setup script** 填写：

```sh
bash scripts/setup-cloud.sh
```

可在 Maintenance script 中使用同一命令。脚本自动定位仓库根目录，在仓库 `.venv` 内安装开发依赖和 CLI，可重复运行。后续使用 `.venv/bin/python` 和 `.venv/bin/claude-config`；脚本不依赖跨会话保留的 shell 激活状态。macOS 专用验证仍由 GitHub macOS 工作流完成。

原生安装冒烟测试须显式启用，使用隔离目录；正常测试不会操作真实账号和配置。
包代码位于 `src/claude_config/`。开发源码与已安装 wheel 相互独立。

## 支持证据与当前边界

七类资源的运行参数、已验证版本、Hook 事件及未验证的运行行为见[参数证据清单](references/resource-parameter-evidence.md)。框架接受、官方字段存在、原生解析和业务生效分别记录；原生新增字段不会自动纳入同步。

0.5.2 支持在 Claude Code Profile 的 `settings.env` 中声明 `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: '1'`。该值必须是字符串；按[原生环境变量文档](https://code.claude.com/docs/en/env-vars)，任何非空值（包括 `'0'`）都会启用此覆盖，空字符串才清除该覆盖。此选项会影响多项非必要流量和功能，不仅是遥测；本机未选中的认证及供应商字段仍保留。

## Claude Desktop Bootstrap 接口

0.1.4 为外部启动器提供明确的 App 路径、数据目录和只读部署模式信息，详见[返回协议](references/report-contract.md#app-启动器使用的目标信息014)。
[Bootstrap 的代码与目标机器 App 构建](https://github.com/LKCY23/claude-desktop-bootstrap)由独立仓库维护，claudespace 在 `apps/claude-desktop-bootstrap/` 以 submodule 固定采用版本；它调用本工具的 plan → apply，并在成功后启动 Desktop。
设置合并、检查、冲突、备份与恢复继续由本工具负责，不新增第二套配置引擎。
升级本工具本身不会替换 Bootstrap、切换供应商或把本机改为第三方部署。

新版 Desktop 的自动检查和订阅 Codex 修复入口见[兼容性自动化](references/desktop-compatibility-automation.md)：Actions 生成待核验草稿 PR，用户在 PR 下委派给 `@codex`，独立 macOS CI 验证修复。无需在仓库保存 OpenAI API Key 或订阅登录凭据；不自动升级用户机器。

Codex App 26.1021.31345 的偏好接口在 0.6.1 完成复验；继续按安装源码签名检查，保留旧接口支持。范围、原生隔离测试及限制见[接口审查](references/codex-app-26102131345-audit.md)。工具升级不自动应用模型或桌面偏好。
