#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::collections::HashMap;
use std::os::windows::process::CommandExt;
use std::process::Command;
use std::sync::Mutex;

use rcm_core::engine::{disk_space, Engine, Options};
use rcm_core::plan::{Change, OnDelete};
use rcm_core::store::Store;
use rcm_core::{Error, Res};
use serde_json::{json, Value};
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::window::{ProgressBarState, ProgressBarStatus};
use tauri::{AppHandle, Emitter, Manager, RunEvent, State, WindowEvent};
use tauri_plugin_dialog::DialogExt;
use tauri_plugin_notification::NotificationExt;

struct App(Res<Engine>);

impl App {
    fn engine(&self) -> Res<&Engine> {
        self.0.as_ref().map_err(Clone::clone)
    }
}

// 디스크나 네트워크를 기다리는 명령이 창을 멈추지 않게 모두 async로 둔다.

#[tauri::command(async)]
fn load(app: State<App>) -> Res<Value> {
    let e = app.engine()?;
    Ok(json!({"pairs": e.pairs(), "run": e.run_view(), "settings": e.settings(), "version": env!("CARGO_PKG_VERSION")}))
}

#[tauri::command(async)]
fn changes(app: State<App>, name: String) -> Res<Vec<Change>> {
    app.engine()?.changes(&name)
}

#[tauri::command(async)]
fn history(app: State<App>) -> Res<Vec<Value>> {
    Ok(app.engine()?.history(200))
}

#[tauri::command(async)]
fn refresh(app: State<App>, name: String) -> Res<()> {
    app.engine()?.refresh(&name, true)
}

#[tauri::command(async)]
fn start(app: State<App>, name: String, changes: Vec<Change>) -> Res<u64> {
    app.engine()?.start(&name, changes)
}

#[tauri::command(async)]
fn stop(app: State<App>) -> Res<()> {
    app.engine()?.stop();
    Ok(())
}

#[tauri::command(async)]
fn set_policy(app: State<App>, name: String, policy: OnDelete) -> Res<()> {
    app.engine()?.set_policy(&name, policy)
}

#[tauri::command(async)]
fn set_options(app: State<App>, check_minutes: u64, transfers: usize) -> Res<()> {
    app.engine()?.set_options(check_minutes, transfers)
}

#[tauri::command(async)]
fn save_pair(app: State<App>, name: String, local: String, remote: String) -> Res<()> {
    app.engine()?.save_pair(&name, &local, &remote)
}

#[tauri::command(async)]
fn remove_pair(app: State<App>, name: String) -> Res<()> {
    app.engine()?.remove_pair(&name)
}

#[tauri::command(async)]
fn remotes(app: State<App>) -> Res<Vec<String>> {
    app.engine()?.rc()?.remotes()
}

#[tauri::command(async)]
fn folders(app: State<App>, fs: String) -> Res<Vec<String>> {
    app.engine()?.rc()?.folders(&fs)
}

/// 양쪽의 (남은 공간, 전체 공간)
#[tauri::command(async)]
fn space(app: State<App>, name: String) -> Res<Value> {
    let e = app.engine()?;
    let pair = e.pairs().into_iter().find(|p| p.name == name).ok_or_else(|| Error::new("등록되지 않은 폴더입니다."))?;
    Ok(json!({"local": disk_space(pair.local.as_ref()), "drive": e.rc()?.about(&pair.remote).ok()}))
}

#[tauri::command(async)]
fn pick_folder(app: AppHandle) -> Option<String> {
    Some(app.dialog().file().blocking_pick_folder()?.into_path().ok()?.display().to_string())
}

/// 탐색기에서 파일을 보여 주거나, 드라이브에서 연다.
#[tauri::command(async)]
fn reveal(app: State<App>, name: String, path: String, drive: bool) -> Res<()> {
    let (local, id) = app.engine()?.locate(&name, &path)?;
    let arg = match (drive, local, id) {
        (false, Some(p), _) => format!("/select,\"{}\"", p.display()),
        (true, _, Some(id)) if id.bytes().all(|b| b.is_ascii_alphanumeric() || b"-_".contains(&b)) =>
            format!("\"https://drive.google.com/open?id={id}\""),
        _ => return Err(Error::new("그쪽에는 없는 파일입니다.")),
    };
    Command::new("explorer.exe").raw_arg(arg).spawn()?;
    Ok(())
}

fn show(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.show();
        let _ = w.unminimize();
        let _ = w.set_focus();
    }
}

fn notify(app: &AppHandle, title: &str, body: String) {
    let watching = app.get_webview_window("main").is_some_and(|w| w.is_focused().unwrap_or(false));
    if !watching {
        let _ = app.notification().builder().title(title).body(body).show();
    }
}

/// 엔진 소식을 화면에 전하고, 창을 안 보고 있을 때는 트레이와 알림으로 알린다.
#[derive(Default)]
struct Announcer {
    pending: Mutex<HashMap<String, u64>>,
    finished: Mutex<u64>,
}

impl Announcer {
    fn tell(&self, app: &AppHandle, event: &str, v: Value) {
        match event {
            "pairs" => self.pairs(app, &v),
            _ => self.run(app, &v),
        }
        let _ = app.emit(event, v);
    }

    fn pairs(&self, app: &AppHandle, v: &Value) {
        let mut total = 0;
        for p in v.as_array().into_iter().flatten() {
            let count: u64 = p["counts"].as_object().into_iter().flatten().filter_map(|(_, c)| c["count"].as_u64()).sum();
            total += count;
            let name = p["name"].as_str().unwrap_or("").to_string();
            let before = self.pending.lock().unwrap().insert(name.clone(), count);
            if before == Some(0) && count > 0 {
                notify(app, &name, format!("바뀐 파일이 {count}개 있습니다."));
            }
        }
        tooltip(app, if total > 0 { format!("rcm: 바뀐 파일 {total}개") } else { "rcm: 모두 맞음".into() });
    }

    fn run(&self, app: &AppHandle, v: &Value) {
        let percent = (v["share"].as_f64().unwrap_or(0.0) * 100.0) as u64;
        let phase = v["phase"].as_str().unwrap_or("");
        let working = !matches!(phase, "done" | "stopped" | "failed");
        if let Some(w) = app.get_webview_window("main") {
            let status = if working { ProgressBarStatus::Normal } else { ProgressBarStatus::None };
            let _ = w.set_progress_bar(ProgressBarState { status: Some(status), progress: Some(percent) });
        }
        if working {
            return tooltip(app, format!("rcm: 맞추는 중 {percent}%"));
        }
        let id = v["id"].as_u64().unwrap_or(0);
        if std::mem::replace(&mut *self.finished.lock().unwrap(), id) != id {
            let failed = v["failed"].as_array().map_or(0, Vec::len);
            let body = match (phase, failed) {
                ("failed", _) => v["error"]["message"].as_str().unwrap_or("시작하지 못했습니다.").to_string(),
                ("stopped", _) => "멈췄습니다. 남은 파일은 다시 맞추면 이어집니다.".into(),
                (_, 0) => format!("{}개를 모두 맞췄습니다.", v["files_done"]),
                _ => format!("{failed}개는 맞추지 못했습니다. 앱에서 이유를 확인하세요."),
            };
            notify(app, v["pair"].as_str().unwrap_or("rcm"), body);
        }
    }
}

fn tooltip(app: &AppHandle, text: String) {
    if let Some(t) = app.tray_by_id("tray") {
        let _ = t.set_tooltip(Some(text));
    }
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| show(app)))
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_notification::init())
        .invoke_handler(tauri::generate_handler![
            load, changes, history, refresh, start, stop, set_policy, set_options, save_pair, remove_pair, remotes, folders,
            space, pick_folder, reveal
        ])
        .setup(|app| {
            let open = MenuItem::with_id(app, "open", "열기", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "종료", true, None::<&str>)?;
            TrayIconBuilder::with_id("tray")
                .icon(app.default_window_icon().unwrap().clone())
                .tooltip("rcm")
                .menu(&Menu::with_items(app, &[&open, &quit])?)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, e| if e.id == "quit" { app.exit(0) } else { show(app) })
                .on_tray_icon_event(|tray, e| {
                    if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = e {
                        show(tray.app_handle());
                    }
                })
                .build(app)?;
            let (handle, announcer) = (app.handle().clone(), Announcer::default());
            let options = Options { home: Store::default_home(), env: vec![], delete_without_trash: false, trash_dir: None };
            let engine = Engine::new(options, move |event, v| announcer.tell(&handle, event, v));
            if let Ok(e) = &engine {
                e.watch();
            }
            app.manage(App(engine));
            Ok(())
        })
        // 닫아도 트레이에 남아 바뀐 파일을 지켜본다. 끝내려면 트레이 메뉴의 "종료".
        .on_window_event(|w, e| if let WindowEvent::CloseRequested { api, .. } = e {
            api.prevent_close();
            let _ = w.hide();
        })
        .build(tauri::generate_context!())
        .expect("앱을 시작하지 못했습니다")
        .run(|app, e| if let RunEvent::Exit = e {
            if let Ok(e) = app.state::<App>().engine() {
                e.close();
            }
        });
}
