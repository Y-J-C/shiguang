use crate::engine::{Engine, Handshake, ManagedEngine};
use serde::Serialize;
use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::{mpsc, Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum EngineState {
    Stopped,
    Starting,
    Ready,
    Backoff,
    Degraded,
    Draining,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct EngineStateEvent {
    pub generation: u64,
    pub state: EngineState,
    pub error: Option<String>,
}

#[derive(Clone, Debug)]
pub struct SupervisorConfig {
    pub liveness_interval: Duration,
    pub health_interval: Duration,
    pub health_timeout: Duration,
    pub health_failures: usize,
    pub backoff: Vec<Duration>,
    pub jitter: bool,
    pub failure_window: Duration,
    pub failure_limit: usize,
    pub stable_reset: Duration,
    pub poll_interval: Duration,
}

impl Default for SupervisorConfig {
    fn default() -> Self {
        Self {
            liveness_interval: Duration::from_secs(2),
            health_interval: Duration::from_secs(10),
            health_timeout: Duration::from_secs(2),
            health_failures: 3,
            backoff: vec![
                Duration::from_secs(1),
                Duration::from_secs(2),
                Duration::from_secs(4),
                Duration::from_secs(8),
                Duration::from_secs(16),
                Duration::from_secs(30),
                Duration::from_secs(60),
            ],
            jitter: true,
            failure_window: Duration::from_secs(300),
            failure_limit: 5,
            stable_reset: Duration::from_secs(300),
            poll_interval: Duration::from_millis(200),
        }
    }
}

pub struct SupervisorSnapshot {
    pub generation: u64,
    pub state: EngineState,
    pub error: Option<String>,
    pub handshake: Option<Handshake>,
}

impl Default for SupervisorSnapshot {
    fn default() -> Self {
        Self {
            generation: 0,
            state: EngineState::Stopped,
            error: None,
            handshake: None,
        }
    }
}

pub type EngineFactory =
    Box<dyn Fn(&Path) -> Result<Box<dyn ManagedEngine>, String> + Send + 'static>;
pub type EngineEventEmitter = Arc<dyn Fn(EngineStateEvent) + Send + Sync>;

#[derive(Debug)]
pub struct SupervisorCore {
    config: SupervisorConfig,
    state: EngineState,
    generation: u64,
    error: Option<String>,
    backoff_index: usize,
    failures: VecDeque<Instant>,
    ready_since: Option<Instant>,
    next_retry: Option<Instant>,
}

impl SupervisorCore {
    pub fn new(config: SupervisorConfig) -> Self {
        Self {
            config,
            state: EngineState::Stopped,
            generation: 0,
            error: None,
            backoff_index: 0,
            failures: VecDeque::new(),
            ready_since: None,
            next_retry: None,
        }
    }

    pub fn state(&self) -> EngineState {
        self.state
    }

    pub fn generation(&self) -> u64 {
        self.generation
    }

    pub fn error(&self) -> Option<&str> {
        self.error.as_deref()
    }

    pub fn begin_start(&mut self) {
        self.state = EngineState::Starting;
        self.error = None;
        self.ready_since = None;
        self.next_retry = None;
    }

    pub fn mark_ready(&mut self, now: Instant) {
        self.generation = self.generation.saturating_add(1);
        self.state = EngineState::Ready;
        self.error = None;
        self.ready_since = Some(now);
        self.next_retry = None;
    }

    fn reset_if_stable(&mut self, now: Instant) {
        if self.state != EngineState::Ready {
            return;
        }
        let Some(since) = self.ready_since else {
            return;
        };
        if now.saturating_duration_since(since) >= self.config.stable_reset {
            self.backoff_index = 0;
            self.failures.clear();
            self.ready_since = Some(now);
        }
    }

    pub fn mark_failure(&mut self, now: Instant, error: String) -> Option<Duration> {
        if matches!(self.state, EngineState::Draining | EngineState::Stopped) {
            return None;
        }
        self.reset_if_stable(now);
        self.ready_since = None;
        self.failures.push_back(now);
        while let Some(first) = self.failures.front() {
            if now.saturating_duration_since(*first) > self.config.failure_window {
                self.failures.pop_front();
            } else {
                break;
            }
        }
        if self.failures.len() >= self.config.failure_limit {
            self.state = EngineState::Degraded;
            self.error = Some(error);
            self.next_retry = None;
            return None;
        }
        let index = self
            .backoff_index
            .min(self.config.backoff.len().saturating_sub(1));
        let base = self
            .config
            .backoff
            .get(index)
            .copied()
            .unwrap_or(Duration::from_secs(60));
        let delay = if self.config.jitter {
            jittered_delay(base)
        } else {
            base
        };
        self.backoff_index = self.backoff_index.saturating_add(1);
        self.state = EngineState::Backoff;
        self.error = Some(error);
        self.next_retry = Some(now + delay);
        Some(delay)
    }

    pub fn tick(&mut self, now: Instant) -> bool {
        if self.state == EngineState::Ready {
            self.reset_if_stable(now);
            return false;
        }
        if self.state == EngineState::Backoff
            && self.next_retry.is_some_and(|retry| now >= retry)
        {
            self.begin_start();
            return true;
        }
        false
    }

    pub fn begin_drain(&mut self) {
        self.state = EngineState::Draining;
        self.ready_since = None;
        self.next_retry = None;
    }

    pub fn mark_stopped(&mut self) {
        self.state = EngineState::Stopped;
        self.error = None;
        self.ready_since = None;
        self.next_retry = None;
    }

    pub fn mark_unavailable(&mut self, error: String) {
        self.state = EngineState::Stopped;
        self.error = Some(error);
        self.ready_since = None;
        self.next_retry = None;
    }

    pub fn manual_retry(&mut self) {
        self.state = EngineState::Starting;
        self.error = None;
        self.backoff_index = 0;
        self.failures.clear();
        self.ready_since = None;
        self.next_retry = None;
    }

    pub fn mark_degraded(&mut self, error: String) {
        self.state = EngineState::Degraded;
        self.error = Some(error);
        self.ready_since = None;
        self.next_retry = None;
    }
}

fn jittered_delay(base: Duration) -> Duration {
    let millis = base.as_millis() as i64;
    let span = (millis / 5).max(1);
    let seed = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_nanos() as i64)
        .unwrap_or(0);
    let spread = span * 2 + 1;
    let offset = seed.rem_euclid(spread) - span;
    Duration::from_millis((millis + offset).max(250) as u64)
}

enum SupervisorCommand {
    Suspend(mpsc::SyncSender<bool>),
    Resume {
        data_dir: PathBuf,
        reply: mpsc::SyncSender<Result<(), String>>,
    },
    Retry(mpsc::SyncSender<Result<(), String>>),
    Shutdown(mpsc::SyncSender<bool>),
}

pub struct EngineSupervisor {
    tx: mpsc::Sender<SupervisorCommand>,
    shared: Arc<Mutex<SupervisorSnapshot>>,
}

impl EngineSupervisor {
    pub fn start(
        data_dir: PathBuf,
        emit: EngineEventEmitter,
    ) -> (Self, Result<(), String>) {
        let factory = default_factory();
        Self::start_with(data_dir, factory, emit, SupervisorConfig::default())
    }

    pub fn unavailable(
        data_dir: PathBuf,
        error: String,
        emit: EngineEventEmitter,
    ) -> Self {
        let factory = default_factory();
        let (supervisor, _) = Self::spawn(
            data_dir,
            factory,
            emit,
            SupervisorConfig::default(),
            InitialMode::Unavailable(error),
        );
        supervisor
    }

    pub(crate) fn start_with(
        data_dir: PathBuf,
        factory: EngineFactory,
        emit: EngineEventEmitter,
        config: SupervisorConfig,
    ) -> (Self, Result<(), String>) {
        Self::spawn(data_dir, factory, emit, config, InitialMode::Start)
    }

    fn spawn(
        data_dir: PathBuf,
        factory: EngineFactory,
        emit: EngineEventEmitter,
        config: SupervisorConfig,
        initial_mode: InitialMode,
    ) -> (Self, Result<(), String>) {
        let (tx, rx) = mpsc::channel();
        let shared = Arc::new(Mutex::new(SupervisorSnapshot::default()));
        let (init_tx, init_rx) = mpsc::sync_channel(1);
        let thread_shared = shared.clone();
        thread::spawn(move || {
            supervisor_loop(
                data_dir,
                rx,
                thread_shared,
                emit,
                factory,
                config,
                init_tx,
                initial_mode,
            );
        });
        let initial = init_rx
            .recv_timeout(Duration::from_secs(55))
            .unwrap_or_else(|_| Err("本地引擎监督器启动超时".to_string()));
        (Self { tx, shared }, initial)
    }

    pub fn snapshot(&self) -> SupervisorSnapshot {
        self.shared
            .lock()
            .map(|snapshot| SupervisorSnapshot {
                generation: snapshot.generation,
                state: snapshot.state,
                error: snapshot.error.clone(),
                handshake: snapshot.handshake.clone(),
            })
            .unwrap_or_default()
    }

    pub fn suspend(&self) -> Result<bool, String> {
        let (reply, receive) = mpsc::sync_channel(1);
        self.tx
            .send(SupervisorCommand::Suspend(reply))
            .map_err(|_| "本地引擎监督器不可用".to_string())?;
        receive
            .recv_timeout(Duration::from_secs(20))
            .map_err(|_| "等待本地引擎停止超时".to_string())
    }

    pub fn resume(&self, data_dir: PathBuf) -> Result<(), String> {
        let (reply, receive) = mpsc::sync_channel(1);
        self.tx
            .send(SupervisorCommand::Resume { data_dir, reply })
            .map_err(|_| "本地引擎监督器不可用".to_string())?;
        receive
            .recv_timeout(Duration::from_secs(55))
            .map_err(|_| "等待本地引擎启动超时".to_string())?
    }

    pub fn retry(&self) -> Result<(), String> {
        let (reply, receive) = mpsc::sync_channel(1);
        self.tx
            .send(SupervisorCommand::Retry(reply))
            .map_err(|_| "本地引擎监督器不可用".to_string())?;
        receive
            .recv_timeout(Duration::from_secs(55))
            .map_err(|_| "等待本地引擎重试超时".to_string())?
    }

    pub fn shutdown(&self) -> bool {
        let (reply, receive) = mpsc::sync_channel(1);
        if self.tx.send(SupervisorCommand::Shutdown(reply)).is_err() {
            return false;
        }
        receive
            .recv_timeout(Duration::from_secs(20))
            .unwrap_or(false)
    }
}

fn default_factory() -> EngineFactory {
    Box::new(|path| {
        Engine::start_in(path)
            .map(|engine| Box::new(engine) as Box<dyn ManagedEngine>)
            .map_err(|error| error.to_string())
    })
}

enum InitialMode {
    Start,
    Unavailable(String),
}

fn publish(
    shared: &Arc<Mutex<SupervisorSnapshot>>,
    emit: &EngineEventEmitter,
    core: &SupervisorCore,
    handshake: Option<Handshake>,
) {
    let event = EngineStateEvent {
        generation: core.generation(),
        state: core.state(),
        error: core.error().map(str::to_string),
    };
    if let Ok(mut snapshot) = shared.lock() {
        *snapshot = SupervisorSnapshot {
            generation: event.generation,
            state: event.state,
            error: event.error.clone(),
            handshake,
        };
    }
    emit(event);
}

fn stop_engine(engine: &mut Option<Box<dyn ManagedEngine>>) -> bool {
    engine
        .take()
        .map(|mut managed| managed.stop())
        .unwrap_or(true)
}

fn attempt_start(
    engine: &mut Option<Box<dyn ManagedEngine>>,
    core: &mut SupervisorCore,
    data_dir: &Path,
    factory: &EngineFactory,
    shared: &Arc<Mutex<SupervisorSnapshot>>,
    emit: &EngineEventEmitter,
    last_liveness: &mut Instant,
    last_health: &mut Instant,
    health_misses: &mut usize,
) -> Result<(), String> {
    core.begin_start();
    publish(shared, emit, core, None);
    match factory(data_dir) {
        Ok(started) => {
            let now = Instant::now();
            core.mark_ready(now);
            *engine = Some(started);
            publish(
                shared,
                emit,
                core,
                engine.as_ref().map(|managed| managed.handshake()),
            );
            *last_liveness = now;
            *last_health = now;
            *health_misses = 0;
            Ok(())
        }
        Err(error) => Err(error),
    }
}

fn handle_failure(
    engine: &mut Option<Box<dyn ManagedEngine>>,
    core: &mut SupervisorCore,
    shared: &Arc<Mutex<SupervisorSnapshot>>,
    emit: &EngineEventEmitter,
    health_misses: &mut usize,
    error: String,
) {
    core.mark_failure(Instant::now(), error);
    publish(shared, emit, core, None);
    stop_engine(engine);
    *health_misses = 0;
}

fn supervisor_loop(
    initial_data_dir: PathBuf,
    rx: mpsc::Receiver<SupervisorCommand>,
    shared: Arc<Mutex<SupervisorSnapshot>>,
    emit: EngineEventEmitter,
    factory: EngineFactory,
    config: SupervisorConfig,
    init_tx: mpsc::SyncSender<Result<(), String>>,
    initial_mode: InitialMode,
) {
    let mut core = SupervisorCore::new(config.clone());
    let mut engine: Option<Box<dyn ManagedEngine>> = None;
    let mut data_dir = initial_data_dir;
    let mut last_liveness = Instant::now();
    let mut last_health = Instant::now();
    let mut health_misses = 0usize;

    let initial = match initial_mode {
        InitialMode::Start => {
            let result = attempt_start(
                &mut engine,
                &mut core,
                &data_dir,
                &factory,
                &shared,
                &emit,
                &mut last_liveness,
                &mut last_health,
                &mut health_misses,
            );
            if let Err(error) = &result {
                core.mark_failure(Instant::now(), error.clone());
                publish(&shared, &emit, &core, None);
            }
            result
        }
        InitialMode::Unavailable(error) => {
            core.mark_unavailable(error.clone());
            publish(&shared, &emit, &core, None);
            Err(error)
        }
    };
    let _ = init_tx.send(initial);

    loop {
        match rx.recv_timeout(config.poll_interval) {
            Ok(SupervisorCommand::Suspend(reply)) => {
                if core.state() == EngineState::Stopped && engine.is_none() {
                    let _ = reply.send(true);
                    continue;
                }
                core.begin_drain();
                publish(&shared, &emit, &core, None);
                let drained = stop_engine(&mut engine);
                core.mark_stopped();
                publish(&shared, &emit, &core, None);
                let _ = reply.send(drained);
            }
            Ok(SupervisorCommand::Resume { data_dir: target, reply }) => {
                if engine.is_some() {
                    core.begin_drain();
                    publish(&shared, &emit, &core, None);
                    stop_engine(&mut engine);
                }
                data_dir = target;
                let result = attempt_start(
                    &mut engine,
                    &mut core,
                    &data_dir,
                    &factory,
                    &shared,
                    &emit,
                    &mut last_liveness,
                    &mut last_health,
                    &mut health_misses,
                );
                if let Err(error) = &result {
                    core.mark_degraded(error.clone());
                    publish(&shared, &emit, &core, None);
                }
                let _ = reply.send(result);
            }
            Ok(SupervisorCommand::Retry(reply)) => {
                if core.state() == EngineState::Ready && engine.is_some() {
                    let _ = reply.send(Ok(()));
                    continue;
                }
                let was_degraded = core.state() == EngineState::Degraded;
                if engine.is_some() {
                    core.begin_drain();
                    publish(&shared, &emit, &core, None);
                    stop_engine(&mut engine);
                }
                core.manual_retry();
                publish(&shared, &emit, &core, None);
                let result = attempt_start(
                    &mut engine,
                    &mut core,
                    &data_dir,
                    &factory,
                    &shared,
                    &emit,
                    &mut last_liveness,
                    &mut last_health,
                    &mut health_misses,
                );
                if let Err(error) = &result {
                    if was_degraded {
                        core.mark_degraded(error.clone());
                    } else {
                        core.mark_failure(Instant::now(), error.clone());
                    }
                    publish(&shared, &emit, &core, None);
                }
                let _ = reply.send(result);
            }
            Ok(SupervisorCommand::Shutdown(reply)) => {
                core.begin_drain();
                publish(&shared, &emit, &core, None);
                let drained = stop_engine(&mut engine);
                core.mark_stopped();
                publish(&shared, &emit, &core, None);
                let _ = reply.send(drained);
                break;
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {
                monitor_tick(
                    &mut core,
                    &mut engine,
                    &mut data_dir,
                    &factory,
                    &shared,
                    &emit,
                    &config,
                    &mut last_liveness,
                    &mut last_health,
                    &mut health_misses,
                );
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                if core.state() != EngineState::Stopped {
                    core.begin_drain();
                    publish(&shared, &emit, &core, None);
                    stop_engine(&mut engine);
                    core.mark_stopped();
                    publish(&shared, &emit, &core, None);
                }
                break;
            }
        }
    }
}

fn monitor_tick(
    core: &mut SupervisorCore,
    engine: &mut Option<Box<dyn ManagedEngine>>,
    data_dir: &mut PathBuf,
    factory: &EngineFactory,
    shared: &Arc<Mutex<SupervisorSnapshot>>,
    emit: &EngineEventEmitter,
    config: &SupervisorConfig,
    last_liveness: &mut Instant,
    last_health: &mut Instant,
    health_misses: &mut usize,
) {
    if core.state() == EngineState::Ready {
        let now = Instant::now();
        core.tick(now);
        if now.saturating_duration_since(*last_liveness) >= config.liveness_interval {
            *last_liveness = now;
            if engine
                .as_mut()
                .map(|managed| !managed.is_running())
                .unwrap_or(true)
            {
                handle_failure(
                    engine,
                    core,
                    shared,
                    emit,
                    health_misses,
                    "本地引擎已退出".to_string(),
                );
                return;
            }
        }
        if core.state() == EngineState::Ready
            && now.saturating_duration_since(*last_health) >= config.health_interval
        {
            *last_health = now;
            let healthy = engine
                .as_ref()
                .map(|managed| managed.health_ok(config.health_timeout))
                .unwrap_or(false);
            if healthy {
                *health_misses = 0;
            } else {
                *health_misses = health_misses.saturating_add(1);
                if *health_misses >= config.health_failures {
                    handle_failure(
                        engine,
                        core,
                        shared,
                        emit,
                        health_misses,
                        "本地引擎健康检查连续失败".to_string(),
                    );
                    return;
                }
            }
        }
    }
    if core.state() == EngineState::Backoff && core.tick(Instant::now()) {
        let result = attempt_start(
            engine,
            core,
            data_dir,
            factory,
            shared,
            emit,
            last_liveness,
            last_health,
            health_misses,
        );
        if let Err(error) = result {
            core.mark_failure(Instant::now(), error);
            publish(shared, emit, core, None);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, Ordering};

    fn config() -> SupervisorConfig {
        SupervisorConfig {
            jitter: false,
            ..SupervisorConfig::default()
        }
    }

    #[test]
    fn backoff_follows_expected_sequence_and_generation_increments() {
        let mut core = SupervisorCore::new(SupervisorConfig {
            failure_limit: 20,
            ..config()
        });
        let mut now = Instant::now();
        core.begin_start();
        core.mark_ready(now);
        assert_eq!(core.generation(), 1);

        for (attempt, expected) in [1, 2, 4, 8, 16, 30, 60].into_iter().enumerate() {
            let delay = core.mark_failure(now, format!("synthetic-{attempt}")).unwrap();
            assert_eq!(delay, Duration::from_secs(expected));
            now += delay;
            assert!(core.tick(now));
            assert_eq!(core.state(), EngineState::Starting);
            core.mark_ready(now);
            assert_eq!(core.generation() as usize, attempt + 2);
        }
    }

    #[test]
    fn five_failures_within_window_enter_degraded() {
        let mut core = SupervisorCore::new(config());
        let mut now = Instant::now();
        core.begin_start();
        core.mark_ready(now);
        for attempt in 0..4 {
            let delay = core.mark_failure(now, format!("failure-{attempt}")).unwrap();
            now += delay;
            assert!(core.tick(now));
            core.mark_ready(now);
        }
        assert!(core.mark_failure(now, "failure-5".to_string()).is_none());
        assert_eq!(core.state(), EngineState::Degraded);
        assert_eq!(core.error(), Some("failure-5"));
        assert!(!core.tick(now + Duration::from_secs(3600)));
        assert_eq!(core.state(), EngineState::Degraded);
    }

    #[test]
    fn stable_run_resets_backoff_and_failure_history() {
        let mut core = SupervisorCore::new(SupervisorConfig {
            failure_limit: 20,
            ..config()
        });
        let start = Instant::now();
        core.begin_start();
        core.mark_ready(start);
        let first = core.mark_failure(start + Duration::from_secs(10), "first".into()).unwrap();
        assert_eq!(first, Duration::from_secs(1));
        let retry_at = start + Duration::from_secs(11);
        assert!(core.tick(retry_at));
        core.mark_ready(retry_at);
        let second = core.mark_failure(start + Duration::from_secs(20), "second".into()).unwrap();
        assert_eq!(second, Duration::from_secs(2));
        let second_retry = start + Duration::from_secs(22);
        assert!(core.tick(second_retry));
        core.mark_ready(second_retry);

        let stable_at = second_retry + Duration::from_secs(300);
        let after_stable = core
            .mark_failure(stable_at, "after-stable".into())
            .unwrap();
        assert_eq!(after_stable, Duration::from_secs(1));
    }

    #[test]
    fn draining_is_terminal_for_automatic_restart() {
        let mut core = SupervisorCore::new(config());
        let now = Instant::now();
        core.begin_start();
        core.mark_ready(now);
        core.begin_drain();
        assert_eq!(core.state(), EngineState::Draining);
        assert!(!core.tick(now + Duration::from_secs(3600)));
        assert!(core.mark_failure(now + Duration::from_secs(3600), "ignored".into()).is_none());
        assert_eq!(core.state(), EngineState::Draining);
        core.mark_stopped();
        assert_eq!(core.state(), EngineState::Stopped);
        assert!(!core.tick(now + Duration::from_secs(7200)));
    }

    #[test]
    fn state_event_never_serializes_credentials() {
        let event = EngineStateEvent {
            generation: 4,
            state: EngineState::Ready,
            error: None,
        };
        let value = serde_json::to_value(event).unwrap();
        assert_eq!(
            value,
            serde_json::json!({"generation": 4, "state": "ready", "error": null})
        );
        assert!(value.get("token").is_none());
        assert!(value.get("handshake").is_none());
    }

    struct FakeEngine {
        handshake: Handshake,
        running: Arc<AtomicBool>,
    }

    impl ManagedEngine for FakeEngine {
        fn handshake(&self) -> Handshake {
            self.handshake.clone()
        }

        fn is_running(&mut self) -> bool {
            self.running.load(Ordering::Acquire)
        }

        fn health_ok(&self, _timeout: Duration) -> bool {
            self.running.load(Ordering::Acquire)
        }

        fn stop(&mut self) -> bool {
            self.running.store(false, Ordering::Release);
            true
        }
    }

    #[test]
    fn supervisor_thread_stops_without_restart_and_bumps_generation_on_resume() {
        let calls = Arc::new(Mutex::new(Vec::<PathBuf>::new()));
        let events = Arc::new(Mutex::new(Vec::<EngineStateEvent>::new()));
        let factory_calls = calls.clone();
        let factory: EngineFactory = Box::new(move |path| {
            factory_calls.lock().unwrap().push(path.to_path_buf());
            Ok(Box::new(FakeEngine {
                handshake: Handshake {
                    base_url: "http://127.0.0.1:12345".to_string(),
                    token: "synthetic-token".to_string(),
                },
                running: Arc::new(AtomicBool::new(true)),
            }) as Box<dyn ManagedEngine>)
        });
        let event_sink = events.clone();
        let emit: EngineEventEmitter = Arc::new(move |event| {
            event_sink.lock().unwrap().push(event);
        });
        let runtime_config = SupervisorConfig {
            liveness_interval: Duration::from_millis(20),
            health_interval: Duration::from_millis(20),
            health_timeout: Duration::from_millis(20),
            health_failures: 3,
            backoff: vec![Duration::from_millis(10)],
            jitter: false,
            failure_window: Duration::from_secs(1),
            failure_limit: 5,
            stable_reset: Duration::from_secs(1),
            poll_interval: Duration::from_millis(5),
        };
        let (supervisor, initial) = EngineSupervisor::start_with(
            PathBuf::from("dir-a"),
            factory,
            emit,
            runtime_config,
        );
        assert!(initial.is_ok());
        assert_eq!(supervisor.snapshot().state, EngineState::Ready);
        assert_eq!(supervisor.snapshot().generation, 1);

        assert!(supervisor.suspend().unwrap());
        assert_eq!(supervisor.snapshot().state, EngineState::Stopped);
        thread::sleep(Duration::from_millis(60));
        assert_eq!(calls.lock().unwrap().len(), 1);

        supervisor.resume(PathBuf::from("dir-b")).unwrap();
        let resumed = supervisor.snapshot();
        assert_eq!(resumed.state, EngineState::Ready);
        assert_eq!(resumed.generation, 2);
        assert_eq!(
            calls.lock().unwrap().last().unwrap(),
            &PathBuf::from("dir-b")
        );
        assert!(supervisor.shutdown());
        assert_eq!(supervisor.snapshot().state, EngineState::Stopped);
        let states: Vec<_> = events
            .lock()
            .unwrap()
            .iter()
            .map(|event| event.state)
            .collect();
        assert!(states.contains(&EngineState::Draining));
        assert!(states.contains(&EngineState::Stopped));
    }
}
