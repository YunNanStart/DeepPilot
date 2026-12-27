//! Plan short, bounded pointer paths. Never simplify away a requested vertex.
use freefall_client_core::lines::Button;
use freefall_client_core::plan::PlannedEvent::{self, *};

type Point = (f64, f64);

fn distance(a: Point, b: Point) -> f64 {
    (a.0 - b.0).hypot(a.1 - b.1)
}

pub fn between(a: Point, b: Point, fraction: f64) -> Point {
    let t = fraction.clamp(0., 1.);
    let u = t * t * (3. - 2. * t);
    (a.0 + (b.0 - a.0) * u, a.1 + (b.1 - a.1) * u)
}

/// A standalone move has time for a short glide. A click's move is never delayed.
pub fn glide(a: Point, b: Point) -> Vec<PlannedEvent> {
    let d = distance(a, b);
    let steps = if d < 12. { 1 } else { (d.sqrt() * 0.32).round().clamp(3., 14.) as usize };
    let mut events = Vec::with_capacity(steps * 2);
    for i in 1..=steps {
        if i > 1 { events.push(Sleep { ms: 4 }); }
        let (x, y) = between(a, b, i as f64 / steps as f64);
        events.push(MouseMove { x, y });
    }
    events
}

pub fn drag(points: &[Point]) -> Vec<PlannedEvent> {
    let [(x,y), ..] = points else { return vec![] };
    let mut events = vec![MouseMove { x: *x, y: *y }, Sleep { ms: 8 }, MouseDown { button: Button::Left }];
    let length: f64 = points.windows(2).map(|w| distance(w[0], w[1])).sum();
    // Distribute a bounded time budget by arc length. Rounding the cumulative
    // timestamp rather than each interval avoids debt on densely sampled paths.
    let duration = (length / 8.).clamp(16., 180.);
    let spacing = (length / 150.).max(9.);
    let mut traveled = 0.;
    let mut last_ms = 0;
    for segment in points.windows(2) {
        let (a, b) = (segment[0], segment[1]);
        let d = distance(a, b);
        if d == 0. { continue; }
        let count = (d / spacing).ceil() as usize;
        for i in 1..=count {
            let u = i as f64 / count as f64;
            let ms = ((traveled + d * u) / length * duration).round() as u64;
            if ms > last_ms {
                events.push(Sleep { ms: ms - last_ms });
                last_ms = ms;
            }
            let (x, y) = if i == count { b } else {
                (a.0 + (b.0 - a.0) * u, a.1 + (b.1 - a.1) * u)
            };
            events.push(MouseMove { x, y });
        }
        traveled += d;
    }
    events.push(MouseUp { button: Button::Left });
    events
}

#[cfg(test)]
mod tests {
    use super::*;

    fn coords(path: &[PlannedEvent]) -> Vec<Point> {
        path.iter().filter_map(|e| match e { MouseMove{x,y} => Some((*x,*y)), _ => None }).collect()
    }

    #[test]
    fn dense_drag_preserves_all_corners_and_endpoint() {
        let pts: Vec<_> = (0..80).map(|i| ((i%2) as f64 * 2000., i as f64 * 3.)).collect();
        let path = drag(&pts);
        let samples = coords(&path);
        assert!(pts.iter().all(|p| samples.contains(p)));
        assert_eq!(samples.last(), pts.last());
        assert!(matches!(path.last(), Some(MouseUp {..})));
        assert_eq!(path.iter().filter(|e| matches!(e, MouseDown {..})).count(), 1);
        assert!(samples.len() <= 231);
        let delay: u64 = path.iter().map(|e| if let Sleep{ms} = e { *ms } else { 0 }).sum();
        assert!(delay <= 188);
    }

    #[test]
    fn direct_drag_and_free_move_have_intermediate_samples_without_overshoot() {
        let a = (-90., 40.);
        let b = (810., 40.);
        for path in [drag(&[a, b]), glide(a, b)] {
            let samples = coords(&path);
            assert!(samples.len() > 5);
            assert_eq!(samples.last(), Some(&b));
            assert!(samples.windows(2).all(|w| w[0].0 < w[1].0 && w[0].1 == 40.));
        }
        assert_eq!(coords(&glide(b, b)), vec![b]);
    }
}
