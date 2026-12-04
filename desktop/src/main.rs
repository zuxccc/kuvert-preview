#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
use std::{
    io::{BufRead, BufReader, Read, Write},
    process::{Child, ChildStdin, Command, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc, Mutex,
    },
    time::{Duration, Instant},
};
use tauri::{Emitter, Manager};
use tauri_plugin_opener::OpenerExt;

const MAX_REQUEST: usize = 512_000;
const MAX_REPLY: u64 = 64 * 1024 * 1024;
struct Core {
    child: Child,
    input: Option<ChildStdin>,
    output: mpsc::Receiver<Result<serde_json::Value, String>>,
    counter: u64,
}
impl Core {
    fn spawn(root: &std::path::Path) -> Result<Self, String> {
        std::fs::create_dir_all(root).map_err(|_| "Не удалось создать каталог данных")?;
        let executable = std::env::current_exe().map_err(|_| "Путь приложения недоступен")?;
        // externalBin is installed beside the native executable; never search PATH.
        let binary = executable
            .parent()
            .ok_or("Каталог приложения недоступен")?
            .join(if cfg!(windows) {
                "mail-core.exe"
            } else {
                "mail-core"
            });
        let mut command = Command::new(binary);
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x08000000);
        }
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|_| "Не удалось запустить Mail Core")?;
        let input = child.stdin.take().ok_or("IPC stdin недоступен")?;
        let mut stdout = BufReader::new(child.stdout.take().ok_or("IPC stdout недоступен")?);
        let (tx, output) = mpsc::sync_channel(1);
        std::thread::spawn(move || loop {
            let mut data = Vec::new();
            let result = stdout
                .by_ref()
                .take(MAX_REPLY + 1)
                .read_until(b'\n', &mut data);
            let value = match result {
                Ok(_) if data.len() as u64 <= MAX_REPLY && data.last() == Some(&b'\n') => {
                    serde_json::from_slice(&data)
                        .map_err(|_| "Некорректный ответ Mail Core".to_string())
                }
                _ => Err("Ответ Mail Core не подтверждён".to_string()),
            };
            let failed = value.is_err();
            if tx.send(value).is_err() || failed {
                break;
            }
        });
        let mut core = Self {
            child,
            input: Some(input),
            output,
            counter: 0,
        };
        let result = (|| {
            let mut nonce = [0u8; 32];
            getrandom::fill(&mut nonce).map_err(|_| "Источник случайности недоступен")?;
            let nonce: String = nonce.iter().map(|v| format!("{v:02x}")).collect();
            core.write(&serde_json::json!({"data_dir":root, "nonce":nonce}))?;
            let response = core.read(15)?;
            if response["ready"] != true || response["nonce"] != nonce || response["protocol"] != 1
            {
                return Err("Не удалось проверить почтовый движок".into());
            }
            Ok(())
        })();
        if let Err(error) = result {
            let _ = core.child.kill();
            let _ = core.child.wait();
            return Err(error);
        }
        Ok(core)
    }
    fn write(&mut self, value: &serde_json::Value) -> Result<(), String> {
        let data = serde_json::to_vec(value).map_err(|_| "Некорректный запрос")?;
        if data.len() > MAX_REQUEST {
            return Err("Слишком большой запрос редактора".into());
        }
        let input = self.input.as_mut().ok_or("Приложение завершает работу")?;
        input
            .write_all(&data)
            .and_then(|_| input.write_all(b"\n"))
            .and_then(|_| input.flush())
            .map_err(|_| "Нет связи с Mail Core. Проверьте состояние отправки".into())
    }
    fn read(&mut self, seconds: u64) -> Result<serde_json::Value, String> {
        self.output
            .recv_timeout(Duration::from_secs(seconds))
            .map_err(|_| {
                "Ответ Mail Core не подтверждён. Проверьте состояние отправки".to_string()
            })?
    }
    fn request(
        &mut self,
        method: String,
        path: String,
        body: Option<String>,
        workspace_generation: Option<u64>,
    ) -> Result<serde_json::Value, String> {
        if !["GET", "POST", "PUT", "DELETE"].contains(&method.as_str())
            || !path.starts_with('/')
            || path.contains(['\r', '\n', '#', '%'])
            || path.len() > 512
        {
            return Err("Операция не разрешена".into());
        }
        self.counter += 1;
        let mut frame =
            serde_json::json!({"id":self.counter,"method":method,"path":path,"body":body});
        if let Some(generation) = workspace_generation {
            frame["workspace_generation"] = serde_json::json!(generation);
        }
        self.write(&frame)?;
        let response = match self.read(120) {
            Ok(value) => value,
            Err(error) => {
                let _ = self.child.kill();
                let _ = self.child.wait();
                return Err(error);
            }
        };
        if response["id"] != self.counter {
            return Err("Ответ другой операции отклонён".into());
        }
        Ok(response)
    }
    fn stop(&mut self) {
        self.input.take(); // EOF: finish current work + stop Sent worker, no new requests
        let deadline = Instant::now() + Duration::from_secs(90);
        while Instant::now() < deadline {
            match self.child.try_wait() {
                Ok(Some(_)) => return,
                Err(_) => break,
                _ => std::thread::sleep(Duration::from_millis(100)),
            }
        }
        let _ = self.child.kill();
        let _ = self.child.wait(); // next launch marks in-flight uncertain
    }
}
struct State {
    core: Mutex<Result<Core, String>>,
    stopping: AtomicBool,
    stopped: AtomicBool,
}
#[tauri::command]
async fn mail_request(
    app: tauri::AppHandle,
    method: String,
    path: String,
    body: Option<String>,
    workspace_generation: Option<u64>,
) -> Result<serde_json::Value, String> {
    if app.state::<State>().stopping.load(Ordering::SeqCst) {
        return Err("Приложение завершает работу".into());
    }
    tauri::async_runtime::spawn_blocking(move || {
        let state = app.state::<State>();
        let mut guard = state.core.lock().map_err(|_| "Перезапустите приложение")?;
        if state.stopping.load(Ordering::SeqCst) {
            return Err("Приложение завершает работу".into());
        }
        let login = path == "/identity/login" && method == "POST";
        let mut response = guard.as_mut().map_err(|e| e.clone())?.request(
            method,
            path,
            body,
            workspace_generation,
        )?;
        if login && response["status"] == 200 {
            let url = response["body"]["authorization_url"]
                .as_str()
                .ok_or("Адрес входа не подтверждён")?;
            let parsed = tauri::Url::parse(url).map_err(|_| "Некорректный адрес входа")?;
            if parsed.scheme() != "https"
                || parsed.host_str().is_none()
                || !parsed.username().is_empty()
                || parsed.password().is_some()
            {
                return Err("Для входа требуется безопасный HTTPS адрес".into());
            }
            app.opener()
                .open_url(url, None::<&str>)
                .map_err(|_| "Не удалось открыть системный браузер")?;
            response["body"]
                .as_object_mut()
                .ok_or("Ответ входа не подтверждён")?
                .remove("authorization_url");
        }
        Ok(response)
    })
    .await
    .map_err(|_| "Почтовая операция не подтверждена".to_string())?
}
#[tauri::command]
fn quit_app(app: tauri::AppHandle) {
    app.exit(0);
}
fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.show();
                let _ = window.set_focus();
            }
        }))
        .invoke_handler(tauri::generate_handler![mail_request, quit_app])
        .setup(|app| {
            let root = app.path().app_local_data_dir()?.join("mail");
            // Startup errors remain actionable in the existing App loading/error UI.
            app.manage(State {
                core: Mutex::new(Core::spawn(&root)),
                stopping: AtomicBool::new(false),
                stopped: AtomicBool::new(false),
            });
            tauri::WebviewWindowBuilder::new(
                app,
                "main",
                tauri::WebviewUrl::App("desktop.html".into()),
            )
            .title("Куверт")
            .inner_size(1180.0, 800.0)
            .min_inner_size(800.0, 600.0)
            .on_navigation(|url| {
                ((url.scheme() == "tauri" && url.host_str() == Some("localhost"))
                    || (url.scheme() == "http" && url.host_str() == Some("tauri.localhost")))
                    && url.path() == "/desktop.html"
            })
            .on_new_window(|_, _| tauri::webview::NewWindowResponse::Deny)
            .build()?;
            Ok(())
        })
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                if window.emit("desktop-quit-requested", ()).is_err() {
                    window.app_handle().exit(0);
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("Native application initialization failed")
        .run(|app, event| {
            if let tauri::RunEvent::ExitRequested { api, .. } = event {
                let state = app.state::<State>();
                if state.stopped.load(Ordering::SeqCst) {
                    return;
                }
                api.prevent_exit(); // repeated Quit must not skip the in-flight drain
                if !state.stopping.swap(true, Ordering::SeqCst) {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        if let Ok(mut guard) = handle.state::<State>().core.lock() {
                            if let Ok(core) = guard.as_mut() {
                                core.stop();
                            }
                        }
                        handle
                            .state::<State>()
                            .stopped
                            .store(true, Ordering::SeqCst);
                        handle.exit(0);
                    });
                }
            }
        });
}
