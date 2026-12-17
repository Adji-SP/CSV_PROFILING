//! TinyML Dynamic Gas Mixtures Classifier — Serial Feeder Mode (ESP32-S3 OTA App)
//!
//! Alur kerja:
//!   1. Firmware di-flash ke ESP32-S3 via OTA
//!   2. ESP32 standby menunggu injeksi data dari laptop via Serial USB (COM port)
//!   3. Protokol baris (diakhiri '\n'):
//!      - START[:nama_run]
//!      - SAMPLE,<actual_idx>,<ch01>,<ch03>,<ch04>,<ch05>,<ch06>,<ch07>,<ch08>,<ch09>,<ch10>,<ch11>,<ch12>,<ch13>,<ch14>,<ch15>,<ch16>
//!      - STOP
//!   4. Setiap SAMPLE diproses on-device (clipping + z-score + MLP 15->32->16->6)
//!      dan hasilnya dikirim real-time ke Dashboard TinyML via MQTT.

mod model_weights;

use anyhow::Result;
use firmware_app_api::{
    tinyml::{self, Complete, Inference, Memory, Model, Snapshot, Timing},
    AppContext,
};
use model_weights::{
    B1, B2, B3, CLASS_NAMES, CLIP_MAX, CLIP_MIN, FEAT_MEAN, FEAT_STD, NUM_CLASSES, NUM_FEATURES,
    W1, W2, W3,
};
use serde_json::json;
use std::{
    io::{self, ErrorKind, Read},
    thread,
    time::{Duration, Instant},
};

#[inline]
fn relu(x: f32) -> f32 {
    if x > 0.0 { x } else { 0.0 }
}

fn softmax(logits: &[f32; NUM_CLASSES]) -> [f32; NUM_CLASSES] {
    let mut max_val = logits[0];
    for i in 1..NUM_CLASSES {
        if logits[i] > max_val {
            max_val = logits[i];
        }
    }
    let mut exps = [0.0f32; NUM_CLASSES];
    let mut sum = 0.0f32;
    for i in 0..NUM_CLASSES {
        let e = (logits[i] - max_val).exp();
        exps[i] = e;
        sum += e;
    }
    for i in 0..NUM_CLASSES {
        exps[i] /= sum;
    }
    exps
}

/// Forward pass TinyML MLP: 15 -> 32 -> 16 -> 6
fn classify(raw_x: &[f32; NUM_FEATURES]) -> (usize, &'static str, f64) {
    let mut x = [0.0f32; NUM_FEATURES];
    for i in 0..NUM_FEATURES {
        let clipped = raw_x[i].clamp(CLIP_MIN[i], CLIP_MAX[i]);
        x[i] = (clipped - FEAT_MEAN[i]) / FEAT_STD[i];
    }

    let mut h1 = [0.0f32; 32];
    for j in 0..32 {
        let mut acc = B1[j];
        for i in 0..NUM_FEATURES {
            acc += x[i] * W1[i * 32 + j];
        }
        h1[j] = relu(acc);
    }

    let mut h2 = [0.0f32; 16];
    for j in 0..16 {
        let mut acc = B2[j];
        for i in 0..32 {
            acc += h1[i] * W2[i * 16 + j];
        }
        h2[j] = relu(acc);
    }

    let mut logits = [0.0f32; NUM_CLASSES];
    for j in 0..NUM_CLASSES {
        let mut acc = B3[j];
        for i in 0..16 {
            acc += h2[i] * W3[i * NUM_CLASSES + j];
        }
        logits[j] = acc;
    }

    let probs = softmax(&logits);
    let mut best_idx = 0usize;
    let mut best_prob = probs[0];
    for i in 1..NUM_CLASSES {
        if probs[i] > best_prob {
            best_prob = probs[i];
            best_idx = i;
        }
    }

    (best_idx, CLASS_NAMES[best_idx], best_prob as f64)
}

/// Baca 1 baris dari stdin (non-blocking safe untuk ESP-IDF VFS console)
fn read_serial_line(buf: &mut Vec<u8>) -> Option<String> {
    let mut stdin = io::stdin();
    let mut byte = [0u8; 1];

    loop {
        match stdin.read(&mut byte) {
            Ok(0) => {
                thread::sleep(Duration::from_millis(10));
                if !buf.is_empty() {
                    continue;
                }
                return None;
            }
            Ok(_) => {
                let b = byte[0];
                if b == b'\n' {
                    let line = String::from_utf8_lossy(buf).trim().to_string();
                    buf.clear();
                    if !line.is_empty() {
                        return Some(line);
                    }
                } else if b != b'\r' && buf.len() < 512 {
                    buf.push(b);
                }
            }
            Err(e) if e.kind() == ErrorKind::WouldBlock || e.kind() == ErrorKind::Interrupted => {
                thread::sleep(Duration::from_millis(10));
            }
            Err(_) => {
                thread::sleep(Duration::from_millis(20));
                return None;
            }
        }
    }
}

fn parse_sample_line(line: &str) -> Option<(Option<usize>, [f32; NUM_FEATURES])> {
    let rest = line.strip_prefix("SAMPLE,")?;
    let parts: Vec<&str> = rest.split(',').collect();
    if parts.len() != NUM_FEATURES + 1 {
        return None;
    }
    let actual_idx = parts[0].trim().parse::<isize>().ok().and_then(|v| {
        if v >= 0 && (v as usize) < NUM_CLASSES {
            Some(v as usize)
        } else {
            None
        }
    });

    let mut x = [0.0f32; NUM_FEATURES];
    for i in 0..NUM_FEATURES {
        x[i] = parts[i + 1].trim().parse::<f32>().ok()?;
    }
    Some((actual_idx, x))
}

struct ActiveRun {
    telemetry: tinyml::Telemetry,
    cycle: u64,
    samples: u64,
    labeled: u64,
    correct: u64,
}

fn begin_run(device_id: &str, cycle: u64, custom_name: Option<&str>) -> Result<ActiveRun> {
    let run_id = tinyml::Telemetry::new_run_id();
    start_named_run(device_id, cycle, custom_name, &run_id, "serial_feeder")
}

fn start_named_run(device_id: &str, cycle: u64, custom_name: Option<&str>, run_id: &str, source: &str) -> Result<ActiveRun> {
    let mut telemetry = tinyml::Telemetry::new(device_id, run_id)?;
    let run_name = custom_name
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .unwrap_or_else(|| format!("DynamicGas SerialFeed #{:04}", cycle));

    let start_meta = tinyml::Start {
        run_name: Some(run_name),
        mode: Some("evaluation".into()),
        model: Some(Model {
            name: Some("enose-dynamic-gas-mlp-v1".into()),
            version: Some("1.0".into()),
            model_format: Some("rust-f32-mlp".into()),
            model_size_bytes: Some(4568),
            class_names: Some(CLASS_NAMES.iter().map(|s| s.to_string()).collect()),
            ..Default::default()
        }),
        ..Default::default()
    };

    telemetry.start_run(
        start_meta,
        json!({
            "dataset": "gas_sensor_array_under_dynamic_gas_mixtures",
            "mode": source,
            "features": NUM_FEATURES,
            "dropped_channel": "ch02"
        }),
    )?;

    Ok(ActiveRun {
        telemetry,
        cycle,
        samples: 0,
        labeled: 0,
        correct: 0,
    })
}

fn finish_run(mut run: ActiveRun) {
    let _ = run.telemetry.complete_run(
        Complete {
            status: Some("completed".into()),
            samples_processed: Some(run.samples),
            ..Default::default()
        },
        json!({
            "cycle": run.cycle,
            "samples": run.samples,
            "labeled": run.labeled,
            "correct": run.correct,
        }),
    );
    log::info!(
        "--- Run #{:04} selesai | Sampel={} | Benar={}/{} ---",
        run.cycle, run.samples, run.correct, run.labeled
    );
}

pub fn setup(_context: &mut AppContext) -> Result<u64> {
    log::info!("==============================================================");
    log::info!(" TinyML Dynamic Gas Classifier — SERIAL FEEDER MODE           ");
    log::info!(" Model  : MLP 15 -> 32 -> 16 -> 6 (4.46 KB, 1142 params)      ");
    log::info!(" Input  : START | SAMPLE,<label>,<15 channels> | STOP         ");
    log::info!("==============================================================");
    Ok(0)
}

fn replay(device_id: &str, id: &str) -> Result<()> {
    let mut run = start_named_run(device_id, 0, Some("E-nose classification replay"), id, "embedded_replay")?;
    let send_samples = (|| -> Result<()> {
        for (i, input) in model_weights::TEST_SAMPLES_X.iter().enumerate() {
            let started = Instant::now();
            let (_, predicted, confidence) = classify(input);
            let elapsed = started.elapsed().as_secs_f64() * 1e6;
            let result = Inference {
                sample_id: json!(i),
                actual_class: Some(CLASS_NAMES[model_weights::TEST_SAMPLES_Y[i]].into()),
                predicted_class: Some(predicted.into()),
                confidence: Some(confidence),
                timing: Some(Timing { inference_us: Some(elapsed), ..Default::default() }),
                system: Some(tinyml::system_metrics()),
                ..Default::default()
            };
            run.telemetry.publish_result(result, json!({"channels":input}))?;
            run.samples += 1;
            thread::sleep(Duration::from_millis(200));
        }
        Ok(())
    })();
    run.telemetry.complete_run(Complete {
        samples_processed: Some(run.samples),
        status: Some(if send_samples.is_ok() { "completed" } else { "failed" }.into()),
        ..Default::default()
    }, json!({"expected_samples":model_weights::TEST_SAMPLES_COUNT}))?;
    send_samples
}

pub fn main(context: AppContext, _state: u64) -> Result<()> {
    let device_id = context.device.device_id.clone();
    thread::Builder::new().name("enose-replay".into()).stack_size(12 * 1024).spawn(move || {
        tinyml::set_replay_ready(true);
        let mut previous = None;
        loop {
            if let Some(id) = tinyml::take_replay() {
                tinyml::set_replay_ready(false);
                if previous.as_ref() != Some(&id) {
                    if let Err(err) = replay(&device_id, &id) { log::warn!("Replay {id} failed: {err}"); }
                    previous = Some(id);
                }
                tinyml::set_replay_ready(true);
            }
            thread::sleep(Duration::from_millis(200));
        }
    })?;
    while !context.network.is_connected() {
        thread::sleep(Duration::from_millis(300));
    }
    log::info!("Wi-Fi OK — Menunggu registrasi OTA dashboard (~30s)...");
    thread::sleep(Duration::from_secs(30));

    println!("READY: Waiting for Serial Feeder (START / SAMPLE,<idx>,<15ch> / STOP)");
    log::info!("ESP32 standby menunggu injeksi data Serial...");

    let mut line_buf: Vec<u8> = Vec::with_capacity(512);
    let mut cycle = 0u64;
    let mut active_run: Option<ActiveRun> = None;

    loop {
        let Some(line) = read_serial_line(&mut line_buf) else {
            continue;
        };

        if line == "PING" {
            println!("PONG");
            continue;
        }

        if line == "START" || line.starts_with("START:") {
            if let Some(prev) = active_run.take() {
                finish_run(prev);
            }
            let custom_name = line.strip_prefix("START:").map(|s| s.trim());
            match begin_run(&context.device.device_id, cycle, custom_name) {
                Ok(run) => {
                    active_run = Some(run);
                    cycle += 1;
                    println!("ACK,START");
                }
                Err(e) => {
                    println!("ERR,START,{e:?}");
                }
            }
            continue;
        }

        if line == "STOP" {
            if let Some(run) = active_run.take() {
                finish_run(run);
            }
            println!("ACK,STOP");
            continue;
        }

        if line.starts_with("SAMPLE,") {
            let Some((actual_idx_opt, x)) = parse_sample_line(&line) else {
                println!("ERR,PARSE");
                continue;
            };

            if active_run.is_none() {
                match begin_run(&context.device.device_id, cycle, None) {
                    Ok(run) => {
                        active_run = Some(run);
                        cycle += 1;
                    }
                    Err(e) => {
                        println!("ERR,AUTO_START,{e:?}");
                        continue;
                    }
                }
            }

            let run = active_run.as_mut().unwrap();
            run.samples += 1;

            let before = Instant::now();
            let (pred_idx, pred_label, confidence) = classify(&x);
            let elapsed_us = before.elapsed().as_micros() as f64;
            let inference_us = elapsed_us;

            let actual_class = actual_idx_opt.map(|i| CLASS_NAMES[i].to_string());
            if let Some(aidx) = actual_idx_opt {
                run.labeled += 1;
                if aidx == pred_idx {
                    run.correct += 1;
                }
            }

            let system = tinyml::system_metrics();
            let result = Inference {
                sample_id: json!(format!("c{:04}-s{:04}", run.cycle, run.samples)),
                actual_class,
                predicted_class: Some(pred_label.to_string()),
                confidence: Some(confidence),
                timing: Some(Timing {
                    inference_us: Some(inference_us),
                    ..Default::default()
                }),
                system: Some(system),
                ..Default::default()
            };

            let other = json!({
                "ch01": x[0],  "ch03": x[1],  "ch04": x[2],  "ch05": x[3],  "ch06": x[4],
                "ch07": x[5],  "ch08": x[6],  "ch09": x[7],  "ch10": x[8],  "ch11": x[9],
                "ch12": x[10], "ch13": x[11], "ch14": x[12], "ch15": x[13], "ch16": x[14],
                "actual_idx": actual_idx_opt,
                "predicted_idx": pred_idx,
            });

            let _ = run.telemetry.publish_result(result, other);

            if run.samples % 20 == 0 {
                let sys = tinyml::system_metrics();
                let _ = run.telemetry.publish_metrics(
                    Snapshot {
                        samples_processed: Some(run.samples),
                        memory: Some(Memory {
                            free_heap_bytes: sys.free_heap_bytes,
                            minimum_free_heap_bytes: sys.minimum_free_heap_bytes,
                            ..Default::default()
                        }),
                        ..Default::default()
                    },
                    json!({
                        "cycle": run.cycle,
                        "correct": run.correct,
                        "labeled": run.labeled
                    }),
                );
            }

            let a_str = actual_idx_opt.map(|v| v.to_string()).unwrap_or_else(|| "-1".into());
            println!(
                "ACK,{},{},{},{:.4},{:.0}",
                run.samples, a_str, pred_idx, confidence, inference_us
            );
            continue;
        }
    }
}
