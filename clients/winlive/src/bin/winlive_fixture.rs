//! Winlive Fixture: deterministic Win32 test target for real GUI e2e tests.
//! Args: --title <title> --x <px> --y <px> --lifetime-ms <ms>
//! Prints `ready pid=N` and on button press prints `pressed id=<id> label=<label> field1=<...> field2=<...>`.
#[cfg(not(windows))]
fn main() {
    eprintln!("winlive-fixture runs on Windows only");
    std::process::exit(2);
}

#[cfg(windows)]
fn main() {
    if let Err(e) = app::run() {
        eprintln!("winlive-fixture: {e}");
        std::process::exit(1);
    }
}

#[cfg(windows)]
mod app {
    use std::io::Write;
    use std::sync::Mutex;

    use windows::Win32::Foundation::{HWND, LPARAM, LRESULT, WPARAM};
    use windows::Win32::Graphics::Gdi::{COLOR_WINDOW, HBRUSH};
    use windows::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows::Win32::UI::WindowsAndMessaging::{
        BN_CLICKED, BS_PUSHBUTTON, CreateWindowExW, DefWindowProcW, DispatchMessageW, ES_AUTOHSCROLL, ES_PASSWORD,
        GetDlgItem, GetMessageW, GetWindowTextW, HMENU, IDC_ARROW, KillTimer, LoadCursorW, MSG, PostQuitMessage,
        RegisterClassW, SW_SHOW, SetTimer, SetWindowTextW, ShowWindow, TranslateMessage, WINDOW_EX_STYLE, WINDOW_STYLE,
        WM_COMMAND, WM_DESTROY, WM_TIMER, WNDCLASSW, WS_BORDER, WS_CHILD, WS_OVERLAPPED, WS_TABSTOP, WS_VISIBLE,
    };
    use windows::core::{w, PCWSTR};

    const FIELD1_ID: i32 = 1;
    const FIELD2_ID: i32 = 4;
    const PASSWORD_ID: i32 = 2;
    static TITLE: Mutex<String> = Mutex::new(String::new());

    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(Some(0)).collect()
    }

    fn label_for(id: usize) -> &'static str {
        match id {
            10 => "确定",
            11 => "保存",
            12 => "取消",
            13 => "提交",
            14 => "发送",
            15 => "删除",
            _ => "未知",
        }
    }

    fn text_of(hwnd: HWND, id: i32) -> String {
        unsafe {
            let Ok(child) = GetDlgItem(Some(hwnd), id) else {
                return String::new();
            };
            let mut buf = [0u16; 1024];
            let n = GetWindowTextW(child, &mut buf);
            String::from_utf16_lossy(&buf[..n.max(0) as usize])
        }
    }

    extern "system" fn wndproc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
        match msg {
            WM_COMMAND => {
                let id = (wparam.0 & 0xFFFF) as i32;
                let notify = ((wparam.0 >> 16) & 0xFFFF) as u32;
                if notify == BN_CLICKED && (10..=15).contains(&id) {
                    let f1 = text_of(hwnd, FIELD1_ID);
                    let f2 = text_of(hwnd, FIELD2_ID);
                    let password_len = unsafe {
                        match GetDlgItem(Some(hwnd), PASSWORD_ID) {
                            Ok(ph) => windows::Win32::UI::WindowsAndMessaging::GetWindowTextLengthW(ph).max(0),
                            Err(_) => 0,
                        }
                    };
                    println!(
                        "pressed id={} label={} field1={} field2={} password_len={}",
                        id,
                        label_for(id as usize),
                        f1,
                        f2,
                        password_len
                    );
                    let _ = std::io::stdout().flush();
                    return LRESULT(0);
                }
                unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) }
            }
            WM_TIMER => unsafe {
                let _ = KillTimer(Some(hwnd), 1);
                PostQuitMessage(0);
                LRESULT(0)
            },
            WM_DESTROY => unsafe {
                PostQuitMessage(0);
                LRESULT(0)
            },
            _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
        }
    }

    fn child(
        parent: HWND,
        class: PCWSTR,
        title: PCWSTR,
        style: u32,
        id: i32,
        rect: [i32; 4],
    ) -> windows::core::Result<HWND> {
        unsafe {
            CreateWindowExW(
                WINDOW_EX_STYLE(0),
                class,
                title,
                WS_CHILD | WS_VISIBLE | WINDOW_STYLE(style),
                rect[0],
                rect[1],
                rect[2],
                rect[3],
                Some(parent),
                Some(HMENU(id as isize as *mut _)),
                None,
                None,
            )
        }
    }

    pub fn run() -> windows::core::Result<()> {
        unsafe {
            let _ = windows::Win32::UI::HiDpi::SetProcessDpiAwarenessContext(
                windows::Win32::UI::HiDpi::DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
            );
        }
        let args: Vec<String> = std::env::args().collect();
        let mut x = 120i32;
        let mut y = 120i32;
        let mut title = String::from("Winlive 测试窗口");
        let mut lifetime_ms = 180_000u32;
        let mut i = 1;
        while i < args.len() {
            match args[i].as_str() {
                "--x" if i + 1 < args.len() => {
                    x = args[i + 1].parse().unwrap_or(120);
                    i += 1;
                }
                "--y" if i + 1 < args.len() => {
                    y = args[i + 1].parse().unwrap_or(120);
                    i += 1;
                }
                "--title" if i + 1 < args.len() => {
                    title = args[i + 1].clone();
                    i += 1;
                }
                "--lifetime-ms" if i + 1 < args.len() => {
                    lifetime_ms = args[i + 1].parse().unwrap_or(180_000);
                    i += 1;
                }
                _ => {}
            }
            i += 1;
        }
        *TITLE.lock().unwrap() = title.clone();

        unsafe {
            let instance = GetModuleHandleW(None)?;
            let class = w!("WinliveFixtureClass");
            let wc = WNDCLASSW {
                lpfnWndProc: Some(wndproc),
                hInstance: instance.into(),
                lpszClassName: class,
                hCursor: LoadCursorW(None, IDC_ARROW)?,
                hbrBackground: HBRUSH((COLOR_WINDOW.0 + 1) as isize as *mut _),
                ..Default::default()
            };
            RegisterClassW(&wc);

            let title_w = wide(&title);
            let hwnd = CreateWindowExW(
                WINDOW_EX_STYLE(0),
                class,
                PCWSTR(title_w.as_ptr()),
                WS_OVERLAPPED | WS_BORDER | WS_VISIBLE,
                x,
                y,
                460,
                300,
                None,
                None,
                Some(instance.into()),
                None,
            )?;
            let _ = SetWindowTextW(hwnd, PCWSTR(title_w.as_ptr()));

            // Labels + fields
            child(hwnd, w!("STATIC"), w!("城市"), 0, 100, [16, 22, 80, 24])?;
            child(hwnd, w!("EDIT"), w!(""), (WS_BORDER | WS_TABSTOP).0 | ES_AUTOHSCROLL as u32, FIELD1_ID, [110, 20, 320, 26])?;
            child(hwnd, w!("STATIC"), w!("备注"), 0, 101, [16, 62, 80, 24])?;
            child(hwnd, w!("EDIT"), w!(""), (WS_BORDER | WS_TABSTOP).0 | ES_AUTOHSCROLL as u32, FIELD2_ID, [110, 60, 320, 26])?;
            child(hwnd, w!("STATIC"), w!("Password"), 0, 102, [16, 102, 80, 24])?;
            child(hwnd, w!("EDIT"), w!(""), (WS_BORDER | WS_TABSTOP).0 | (ES_PASSWORD | ES_AUTOHSCROLL) as u32, PASSWORD_ID, [110, 100, 320, 26])?;

            // Buttons
            child(hwnd, w!("BUTTON"), w!("确定"), WS_TABSTOP.0 | BS_PUSHBUTTON as u32, 10, [16, 160, 90, 36])?;
            child(hwnd, w!("BUTTON"), w!("保存"), WS_TABSTOP.0 | BS_PUSHBUTTON as u32, 11, [120, 160, 90, 36])?;
            child(hwnd, w!("BUTTON"), w!("取消"), WS_TABSTOP.0 | BS_PUSHBUTTON as u32, 12, [224, 160, 90, 36])?;
            child(hwnd, w!("BUTTON"), w!("提交"), WS_TABSTOP.0 | BS_PUSHBUTTON as u32, 13, [328, 160, 100, 36])?;
            child(hwnd, w!("BUTTON"), w!("发送"), WS_TABSTOP.0 | BS_PUSHBUTTON as u32, 14, [16, 214, 90, 36])?;
            child(hwnd, w!("BUTTON"), w!("删除"), WS_TABSTOP.0 | BS_PUSHBUTTON as u32, 15, [120, 214, 90, 36])?;

            let _ = ShowWindow(hwnd, SW_SHOW);
            SetTimer(Some(hwnd), 1, lifetime_ms, None);
            println!("ready pid={}", std::process::id());
            let _ = std::io::stdout().flush();

            let mut msg = MSG::default();
            while freefall_windows::hooks::pumped(GetMessageW(&mut msg, None, 0, 0).0)
                == freefall_windows::hooks::Pumped::Message
            {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }
        Ok(())
    }
}
