use freefall_windows::win::{self, ax::WinAx};

fn main() {
    let r0 = win::init();
    let ax0 = WinAx::new(true);
    println!("main: init={:?} winax_ok={}", r0, ax0.is_ok());
    drop(ax0);

    let mut hs = Vec::new();
    for i in 0..3 {
        hs.push(std::thread::spawn(move || {
            let ri = win::init();
            let ax = WinAx::new(true);
            // Also test WinAx::new(false)
            let ax2 = WinAx::new(false);
            format!("worker {}: init={:?} ax_true={:?} ax_false={:?}", i, ri, ax.as_ref().err(), ax2.as_ref().err())
        }));
    }
    for h in hs {
        println!("{}", h.join().unwrap());
    }
}
