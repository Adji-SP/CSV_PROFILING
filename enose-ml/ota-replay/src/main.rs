mod kernel;

use anyhow::Result;
use firmware_app_api::{tinyml, AppContext};
use serde_json::json;
use std::{thread, time::{Duration, Instant}};

const SAMPLES: &[u8] = include_bytes!("samples.bin");
const WEIGHTS: &[u8] = include_bytes!("weights.bin");
const SCALING: &[u8] = include_bytes!("scaling.bin");

fn replay(context: &AppContext, id: &str) -> Result<()> {
    let mut metadata = include_str!("metadata.txt").lines();
    let gas = metadata.next().unwrap();
    let variant = metadata.next().unwrap();
    let cohort = metadata.next().unwrap();
    let total = SAMPLES.len() / kernel::SAMPLE_BYTES;
    let mut telemetry = tinyml::Telemetry::new(&context.device.device_id, id)?;
    telemetry.start_run(tinyml::Start {
        run_name: Some(format!("TCN {gas} {variant}")),
        mode: Some("evaluation".into()),
        model: Some(tinyml::Model {
            name: Some(format!("TCN {gas} {variant}")),
            version: Some(cohort.into()),
            model_size_bytes: Some(WEIGHTS.len() as u64),
            ..Default::default()
        }),
        ..Default::default()
    }, json!({"cohort":cohort,"expected_samples":total}))?;
    let mut workspace = kernel::Workspace::new();
    let mut sent = 0;
    let result = (|| -> Result<()> {
        for (i, sample) in SAMPLES.chunks_exact(kernel::SAMPLE_BYTES).enumerate() {
            let start = Instant::now();
            let output = workspace.infer(sample, SCALING, WEIGHTS, variant == "int8-weights");
            let elapsed = start.elapsed().as_secs_f64() * 1e6;
            let actual = [kernel::f32_at(sample, 1008), kernel::f32_at(sample, 1009)];
            let class = |a: bool, b: bool| (u8::from(a)*2 + u8::from(b)).to_string();
            telemetry.publish_result(tinyml::Inference {
                sample_id: json!(i),
                actual_class: Some(class(actual[0]>0.,actual[1]>0.)),
                predicted_class: Some(class(output[2]>0.,output[3]>0.)),
                timing: Some(tinyml::Timing { inference_us: Some(elapsed), ..Default::default() }),
                system: Some(tinyml::system_metrics()),
                ..Default::default()
            }, json!({"cohort":cohort,"variant":variant,"gas":gas,
                "actual_ppm":actual,"predicted_ppm":[output[0],output[1]]}))?;
            sent += 1;
            thread::sleep(Duration::from_millis(250));
        }
        Ok(())
    })();
    telemetry.complete_run(tinyml::Complete {
        status: Some(if result.is_ok() {"completed"} else {"failed"}.into()),
        samples_processed: Some(sent),
        ..Default::default()
    }, json!({"expected_samples":total}))?;
    result
}

pub fn setup(_: &mut AppContext) -> Result<()> {
    Ok(())
}

pub fn main(context: AppContext, _: ()) -> Result<()> {
    let mut previous = None;
    loop {
        tinyml::set_replay_ready(context.network.is_connected());
        if let Some(id) = tinyml::take_replay() {
            tinyml::set_replay_ready(false);
            if previous.as_ref() != Some(&id) {
                if let Err(error) = replay(&context, &id) {
                    log::warn!("TCN replay {id} failed: {error}");
                }
                previous = Some(id);
            }
        }
        thread::sleep(Duration::from_millis(200));
    }
}
