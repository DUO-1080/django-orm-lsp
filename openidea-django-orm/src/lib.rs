//! OpenIDEA 插件：把 `django-orm-lsp` 接到 Django 项目上。
//!
//! 插件本身不注册 LSP（宿主 API 不支持），职责是：
//! - 检测 `manage.py` 与 `.venv/venv/env/.env` 解释器；
//! - 把 `[languageServers.django-orm-lsp]` 合并写入项目 `.openidea/settings.toml`（先备份）；
//! - 状态栏与 `Django: Show ORM LSP status` 展示检测/索引状态；
//! - `Django: Refresh ORM index` 通过自定义方法 `django-orm-lsp/refresh` 让运行中的 LSP 重建索引。

use openidea_plugin::{
    Context, Error, Invocation, LogLevel, NotificationLevel, Plugin, StatusItem, host, register_plugin,
};

const SERVER: &str = "django-orm-lsp";
const STATUS_ID: &str = "django-orm";
const CONFIG_PATH: &str = ".openidea/settings.toml";
const BACKUP_PATH: &str = ".openidea/settings.toml.bak";
const VENV_DIRS: [&str; 4] = [".venv", "venv", "env", ".env"];

#[derive(Default)]
struct DjangoOrm;

impl Plugin for DjangoOrm {
    fn activate(&mut self, ctx: &Context) -> Result<(), Error> {
        host::log(
            LogLevel::Info,
            &format!("django-orm-lsp plugin {} activated", ctx.plugin_version),
        );
        Ok(())
    }

    fn run_command(
        &mut self,
        id: &str,
        ctx: &Invocation,
        _arg: Option<&str>,
    ) -> Result<Option<String>, Error> {
        match id {
            "configure" => configure(ctx),
            "refresh" => refresh(ctx),
            "status" => status(ctx),
            other => Err(Error::NotFound(format!("command {other}"))),
        }
    }
}

// ---------------------------------------------------------------- 命令

fn configure(ctx: &Invocation) -> Result<Option<String>, Error> {
    let project = ctx.project().ok_or("open a Django project first")?;
    let root = project.root()?;
    if !project.exists("manage.py")? {
        return Err(format!("{root} is not a Django project: manage.py not found").into());
    }

    let launch = detect_launch(&project)?;
    let block = server_block(&launch);

    let existing = if project.exists(CONFIG_PATH)? {
        project.read_file(CONFIG_PATH)?
    } else {
        String::new()
    };
    let merged = merge_settings(&existing, &block)?;
    if !existing.trim().is_empty() {
        let _ = project.write_file(BACKUP_PATH, &existing);
    }
    project.write_file(CONFIG_PATH, &merged)?;

    let body = format!(
        "已写入 {CONFIG_PATH}\n命令：{}\n\n若补全无效，请在项目解释器里安装本服务：\n  pip install django-orm-lsp\n已有配置备份在 {BACKUP_PATH}；重载插件或重开项目后生效。",
        launch.command
    );
    host::notify(NotificationLevel::Info, "Django ORM LSP configured", &body);
    set_status("Django ORM ✓", &format!("已配置 · {}", launch.command));
    host::log(LogLevel::Info, &body);
    Ok(Some(body))
}

fn refresh(ctx: &Invocation) -> Result<Option<String>, Error> {
    let project = ctx.project().ok_or("open a Django project first")?;
    match project.language_server_request(SERVER, "django-orm-lsp/refresh", None) {
        Ok(raw) => {
            let summary = summarize(&raw);
            host::notify(NotificationLevel::Info, "Django ORM index refreshed", &summary);
            set_status("Django ORM ✓", &summary);
            Ok(Some(summary))
        }
        Err(Error::NotFound(_)) => {
            let body = "django-orm-lsp 没有在运行。先执行 Django: Configure ORM LSP，然后重载插件/重开项目；保存 models.py 也会自动重建索引。";
            host::notify(NotificationLevel::Warning, "Django ORM LSP is not running", body);
            set_status("Django ORM", "LSP 未运行");
            Ok(None)
        }
        Err(error) => Err(error),
    }
}

fn status(ctx: &Invocation) -> Result<Option<String>, Error> {
    let Some(project) = ctx.project() else {
        host::notify(
            NotificationLevel::Warning,
            "Django ORM LSP",
            "没有打开的项目。",
        );
        return Ok(None);
    };
    let root = project.root()?;
    let manage = project.exists("manage.py")?;
    let configured = project.exists(CONFIG_PATH)?;

    let mut lines = vec![
        format!("项目：{root}"),
        format!(
            "manage.py：{}",
            if manage { "找到" } else { "未找到（可能不是 Django 项目）" }
        ),
        format!(
            "配置：{}",
            if configured {
                format!("已写入 {CONFIG_PATH}")
            } else {
                "未配置，运行 Django: Configure ORM LSP".to_string()
            }
        ),
    ];
    match interpreter(&project)? {
        Some(python) => lines.push(format!("解释器：{python}")),
        None => lines.push("解释器：未找到 .venv/venv（配置时会回退 python3）".to_string()),
    }

    match project.language_server_request(SERVER, "django-orm-lsp/status", None) {
        Ok(raw) => {
            let summary = summarize(&raw);
            lines.push(format!("索引：{summary}"));
            set_status("Django ORM ✓", &summary);
        }
        Err(_) => {
            lines.push("索引：LSP 未运行".to_string());
            set_status("Django ORM", "LSP 未运行");
        }
    }

    let body = lines.join("\n");
    host::notify(NotificationLevel::Info, "Django ORM LSP", &body);
    Ok(Some(body))
}

// ---------------------------------------------------------------- 检测

/// LSP 的启动方式：优先 venv 里 pip 装出的 `django-orm-lsp` 可执行文件，
/// 否则用解释器 `python -m django_orm_lsp`（要求包已安装在该解释器环境）。
struct Launch {
    command: String,
    module: bool,
}

fn detect_launch(project: &openidea_plugin::Project) -> Result<Launch, Error> {
    let root = project.root()?;
    for dir in VENV_DIRS {
        for rel in [
            format!("{dir}/bin/django-orm-lsp"),
            format!("{dir}/Scripts/django-orm-lsp.exe"),
        ] {
            if project.exists(&rel)? {
                return Ok(Launch { command: join(&root, &rel), module: false });
            }
        }
    }
    let python = match host::setting_string("pythonInterpreter") {
        Some(value) if !value.trim().is_empty() => value.trim().to_string(),
        _ => interpreter(&project)?.unwrap_or_else(|| "python3".to_string()),
    };
    Ok(Launch { command: python, module: true })
}

/// 依次尝试 `.venv` / `venv` / `env` / `.env` 下 Unix 与 Windows 的解释器路径。
fn interpreter(project: &openidea_plugin::Project) -> Result<Option<String>, Error> {
    let root = project.root()?;
    for dir in VENV_DIRS {
        for rel in [
            format!("{dir}/bin/python"),
            format!("{dir}/Scripts/python.exe"),
        ] {
            if project.exists(&rel)? {
                return Ok(Some(join(&root, &rel)));
            }
        }
    }
    Ok(None)
}

// ---------------------------------------------------------------- 配置生成

fn server_block(launch: &Launch) -> String {
    let args = if launch.module {
        "args = [\"-m\", \"django_orm_lsp\", \"--stdio\"]"
    } else {
        "args = [\"--stdio\"]"
    };
    format!(
        "[languageServers.{SERVER}]\n\
         enabled = true\n\
         languages = [\"python\"]\n\
         command = \"{}\"\n\
         {args}\n\
         # 源码 checkout 开发模式（无需 pip 安装）：改 command 为解释器并取消下行注释\n\
         # env = {{ PYTHONPATH = \"/absolute/path/to/this-repo\" }}\n\
         rootMarkers = [\"manage.py\"]\n\
         features = [\"completion\", \"hover\", \"definition\"]\n",
        toml_string(&launch.command)
    )
}

/// 结构性合并：用 `toml_edit` 解析现有文件（无效 TOML 直接报错，不落盘），
/// 移除旧的 `[languageServers.<SERVER>]` 表（含行内注释的表头也能识别），
/// 再插入新表；其余内容（含注释与格式）原样保留。
fn merge_settings(existing: &str, block: &str) -> Result<String, Error> {
    let mut doc = existing
        .parse::<toml_edit::DocumentMut>()
        .map_err(|e| Error::Failed(format!("existing {CONFIG_PATH} is not valid TOML: {e}")))?;
    let block_doc = block
        .parse::<toml_edit::DocumentMut>()
        .map_err(|e| Error::Failed(format!("generated block is not valid TOML: {e}")))?;
    let new_table = block_doc["languageServers"][SERVER].clone();

    let root = doc.as_table_mut();
    let servers = root
        .entry("languageServers")
        .or_insert(toml_edit::Item::Table(toml_edit::Table::new()));
    let servers = servers.as_table_mut().ok_or_else(|| {
        Error::Failed(format!(
            "{CONFIG_PATH}: `languageServers` is not a table; fix it manually first"
        ))
    })?;
    servers.insert(SERVER, new_table);
    Ok(doc.to_string())
}

fn toml_string(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for ch in value.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '"' => out.push_str("\\\""),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            other => out.push(other),
        }
    }
    out
}

fn join(root: &str, rel: &str) -> String {
    if root.ends_with('/') || root.ends_with('\\') {
        format!("{root}{rel}")
    } else {
        format!("{root}/{rel}")
    }
}

// ---------------------------------------------------------------- 杂项

fn summarize(raw: &str) -> String {
    if let Ok(value) = serde_json::from_str::<serde_json::Value>(raw) {
        let number = |key: &str| {
            value
                .get(key)
                .and_then(|v| v.as_u64())
                .map(|n| n.to_string())
                .unwrap_or_else(|| "?".to_string())
        };
        return format!(
            "models={} errors={} managers={}",
            number("models"),
            number("errors"),
            number("managers")
        );
    }
    raw.trim().to_string()
}

fn set_status(text: &str, tooltip: &str) {
    host::set_status_item(
        STATUS_ID,
        &StatusItem {
            text: text.to_string(),
            tooltip: Some(tooltip.to_string()),
            command: Some("status".to_string()),
        },
    );
}

register_plugin!(DjangoOrm);

// ---------------------------------------------------------------- 测试

#[cfg(test)]
mod tests {
    use super::*;
    use openidea_plugin::mock::MockHost;

    #[test]
    fn merge_into_empty_file() {
        let block = server_block(&Launch { command: "/p/.venv/bin/python".into(), module: true });
        let merged = merge_settings("", &block).expect("merge");
        assert!(merged.contains("[languageServers.django-orm-lsp]"));
        assert!(merged.contains("command = \"/p/.venv/bin/python\""));
        assert!(merged.contains("args = [\"-m\", \"django_orm_lsp\", \"--stdio\"]"));
        // 公共版不写 env；只留开发模式注释。
        assert!(!merged.lines().any(|l| l.trim_start().starts_with("env =")));
    }

    #[test]
    fn merge_replaces_old_table_and_keeps_others() {
        let existing = "[editor]\ntheme = \"dark\"\n\n[languageServers.django-orm-lsp]\nenabled = false\ncommand = \"old\"\n\n[languages.python]\nx = 1\n";
        let block = server_block(&Launch { command: "python3".into(), module: true });
        let merged = merge_settings(existing, &block).expect("merge");

        assert!(merged.contains("theme = \"dark\""), "{merged}");
        assert!(merged.contains("[languages.python]"), "{merged}");
        assert!(merged.contains("x = 1"), "{merged}");
        assert!(!merged.contains("command = \"old\""), "{merged}");
        assert_eq!(merged.matches("[languageServers.django-orm-lsp]").count(), 1, "{merged}");
        assert!(merged.contains("command = \"python3\""), "{merged}");
    }

    /// Reviewer 的 [P2] 回归：旧表头带行内注释时也必须被识别并替换，
    /// 且输出必须是合法 TOML（恰好一张表）。
    #[test]
    fn merge_recognizes_table_header_with_inline_comment() {
        let existing = "[editor]\nfontSize = 18\n\n[languageServers.django-orm-lsp] # project-specific server\ncommand = \"old\"\n";
        let block = server_block(&Launch { command: "python3".into(), module: true });
        let merged = merge_settings(existing, &block).expect("merge");

        assert_eq!(merged.matches("[languageServers.django-orm-lsp]").count(), 1, "{merged}");
        assert!(!merged.contains("command = \"old\""), "{merged}");
        assert!(merged.contains("command = \"python3\""), "{merged}");
        assert!(merged.contains("fontSize = 18"), "{merged}");
        // 能被严格解析（toml_edit 往返），无重复表。
        merged.parse::<toml_edit::DocumentMut>().expect("output must be valid TOML");
    }

    /// 现有文件不是合法 TOML 时拒绝写入，原文件保持不动。
    #[test]
    fn configure_rejects_invalid_existing_toml() {
        let host = MockHost::install().with_capabilities(&["project.read", "project.write"]);
        host.add_file("manage.py", "# manage\n");
        host.add_file(".openidea/settings.toml", "[languageServers\nbroken = \n");

        let error = DjangoOrm
            .run_command("configure", &host.invocation(), None)
            .expect_err("must reject invalid TOML");
        assert!(format!("{error}").contains("TOML"), "{error}");

        let project = host::invoking_project().expect("project");
        assert_eq!(
            project.read_file(CONFIG_PATH).expect("config"),
            "[languageServers\nbroken = \n",
            "原文件不能被改动"
        );
        assert!(project.read_file(BACKUP_PATH).is_err(), "不应产生备份");
    }

    /// `languageServers` 存在但不是表（如内联值）时报错而不是写坏文件。
    #[test]
    fn configure_rejects_non_table_language_servers() {
        let host = MockHost::install().with_capabilities(&["project.read", "project.write"]);
        host.add_file("manage.py", "# manage\n");
        host.add_file(".openidea/settings.toml", "languageServers = \"oops\"\n");

        let error = DjangoOrm
            .run_command("configure", &host.invocation(), None)
            .expect_err("must reject");
        assert!(format!("{error}").contains("not a table"), "{error}");
    }

    #[test]
    fn toml_escapes_windows_paths() {
        assert_eq!(
            toml_string(r"C:\Users\a\.venv\Scripts\python.exe"),
            r"C:\\Users\\a\\.venv\\Scripts\\python.exe"
        );
        assert_eq!(toml_string("a\"b"), "a\\\"b");
    }

    #[test]
    fn configure_uses_python_module_without_env() {
        let host = MockHost::install().with_capabilities(&["project.read", "project.write"]);
        host.add_file("manage.py", "# manage\n");
        host.add_file(".venv/bin/python", "");
        host.add_file(
            ".openidea/settings.toml",
            "[editor]\ntheme = \"dark\"\n\n[languageServers.django-orm-lsp]\nenabled = false\n",
        );

        DjangoOrm
            .run_command("configure", &host.invocation(), None)
            .expect("configure");

        let project = host::invoking_project().expect("project");
        let config = project.read_file(CONFIG_PATH).expect("config");
        assert!(config.contains("[editor]\ntheme = \"dark\""), "{config}");
        assert!(config.contains("command = \"/project/.venv/bin/python\""), "{config}");
        assert!(config.contains("args = [\"-m\", \"django_orm_lsp\", \"--stdio\"]"), "{config}");
        assert!(project.read_file(BACKUP_PATH).is_ok());
        assert_eq!(
            host.status_items().get(STATUS_ID).map(|item| item.text.as_str()),
            Some("Django ORM ✓")
        );
    }

    #[test]
    fn configure_prefers_console_script() {
        let host = MockHost::install().with_capabilities(&["project.read", "project.write"]);
        host.add_file("manage.py", "# manage\n");
        host.add_file(".venv/bin/django-orm-lsp", "");

        DjangoOrm
            .run_command("configure", &host.invocation(), None)
            .expect("configure");

        let project = host::invoking_project().expect("project");
        let config = project.read_file(CONFIG_PATH).expect("config");
        assert!(config.contains("command = \"/project/.venv/bin/django-orm-lsp\""), "{config}");
        assert!(config.contains("args = [\"--stdio\"]"), "{config}");
    }

    #[test]
    fn interpreter_setting_overrides_venv_detection() {
        let host = MockHost::install().with_capabilities(&["project.read", "project.write"]);
        host.add_file("manage.py", "# manage\n");
        host.add_file(".venv/bin/python", "");
        host.set_setting("pythonInterpreter", "\"/usr/local/bin/py313\"");

        DjangoOrm
            .run_command("configure", &host.invocation(), None)
            .expect("configure");

        let project = host::invoking_project().expect("project");
        let config = project.read_file(CONFIG_PATH).expect("config");
        assert!(config.contains("command = \"/usr/local/bin/py313\""), "{config}");
    }

    #[test]
    fn refresh_uses_custom_lsp_method() {
        let host = MockHost::install().with_capabilities(&[
            "project.read",
            "project.write",
            "lsp:django-orm-lsp",
        ]);
        host.set_language_server_response(
            SERVER,
            "django-orm-lsp/refresh",
            r#"{"models":142,"errors":0,"managers":53}"#,
        );

        let out = DjangoOrm
            .run_command("refresh", &host.invocation(), None)
            .expect("refresh")
            .expect("summary");

        assert_eq!(out, "models=142 errors=0 managers=53");
        let requests = host.language_server_requests();
        assert_eq!(requests.len(), 1);
        assert_eq!(requests[0].server, SERVER);
        assert_eq!(requests[0].method, "django-orm-lsp/refresh");
    }

    #[test]
    fn configure_rejects_non_django_project() {
        let host = MockHost::install().with_capabilities(&["project.read", "project.write"]);
        let error = DjangoOrm
            .run_command("configure", &host.invocation(), None)
            .expect_err("must reject");
        assert!(format!("{error}").contains("manage.py"));
    }
}
