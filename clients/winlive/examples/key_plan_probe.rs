use freefall_client_core::lines::parse;
use freefall_client_core::plan::plan_unmapped;
use freefall_windows::keys::{records_with, VirtualScreen};

fn main() {
    let scr: VirtualScreen = [0, 0, 1920, 1280];
    for s in ["press ctrl+a", "press Delete", "press #1", "press Return"] {
        let l = parse(s).unwrap();
        println!("line={:?} parsed={:?}", s, l);
        if let Ok(ev) = plan_unmapped(&l) {
            let recs = records_with(&ev, scr, &|_| None).unwrap();
            for r in &recs {
                println!("   rec={:?}", r);
            }
        }
    }
}
