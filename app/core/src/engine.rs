//! 페어의 상태를 지켜보고, 고른 일을 차례로 실행한다.

use std::collections::{BTreeMap, HashMap, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering::SeqCst};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

use notify::{RecommendedWatcher, RecursiveMode, Watcher};
use serde::Serialize;
use serde_json::{json, Value};

use crate::paths::{key, Ignore, TEMP_SUFFIX};
use crate::plan::{self, Change, Kind, OnDelete, Plan};
use crate::rclone::{is_disk, with_trash, Rclone};
use crate::scan::{on_disk, scan_local, Meta};
use crate::store::{Pair, Settings, Snapshot, Store};
use crate::{Error, Res};

const SPACE_MARGIN: u64 = 1 << 30;
/// 이보다 작은 파일은 끝날 때까지 한 번에 기다린다. 끝났는지 되묻지 않아 작은 파일이 많을 때 빠르다.
const SMALL: u64 = 4 << 20;
/// 진행률에서 파일 하나를 여는 수고를 이만큼 옮긴 것으로 친다. 작은 파일만 남아도 진행률이 멈추지 않는다.
const PER_FILE: u64 = 4 << 20;
const GB: f64 = SPACE_MARGIN as f64;

type Emit = Box<dyn Fn(&str, Value) + Send + Sync>;

pub struct Options {
    pub home: PathBuf,
    /// rclone에 넘길 환경 변수 (시험용)
    pub env: Vec<(String, String)>,
    /// 휴지통이 없는 저장소에서도 지우기를 허용한다. 시험에서만 켠다.
    pub delete_without_trash: bool,
    /// Windows 휴지통 대신 쓸 폴더 (시험용)
    pub trash_dir: Option<PathBuf>,
}

#[derive(Debug, Clone, Default, Serialize)]
pub struct Count {
    pub count: usize,
    pub bytes: u64,
}

#[derive(Debug, Clone, Serialize)]
pub struct PairView {
    pub name: String,
    pub local: String,
    pub remote: String,
    pub on_delete: OnDelete,
    pub checking: bool,
    pub error: Option<Error>,
    pub checked_at: i64,
    pub same: usize,
    pub files: Count,
    pub counts: BTreeMap<Kind, Count>,
    pub dupes: Vec<String>,
    pub mass_delete: bool,
    /// 할 일이 바뀔 때마다 커진다. 화면은 이 값이 바뀌면 목록을 다시 읽는다.
    pub rev: u64,
}

struct PairState {
    pair: Pair,
    snap: Snapshot,
    plan: Plan,
    checking: bool,
    error: Option<Error>,
    rev: u64,
    /// 같은 페어를 동시에 두 번 읽지 않게 한다.
    reading: Arc<Mutex<()>>,
}

#[derive(Debug, Clone, Serialize)]
pub struct Active {
    pub path: String,
    pub kind: Kind,
    pub size: u64,
    pub bytes: u64,
    pub speed: f64,
}

#[derive(Debug, Clone, Serialize)]
pub struct Finished {
    pub path: String,
    pub to: Option<String>,
    pub kind: Kind,
    pub size: u64,
    pub error: Option<Error>,
}

#[derive(Debug, Clone, Serialize)]
pub struct RunView {
    pub id: u64,
    pub pair: String,
    pub phase: Phase,
    pub files: usize,
    pub files_done: usize,
    pub bytes: u64,
    pub bytes_done: u64,
    pub speed: f64,
    pub active: Vec<Active>,
    /// 끝난 것 중 최근 것부터 (화면용으로 일부만)
    pub recent: Vec<Finished>,
    pub failed: Vec<Finished>,
    pub error: Option<Error>,
    pub started_at: i64,
    pub seconds: f64,
    /// 0에서 1까지
    pub share: f64,
    pub waiting: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Phase {
    Preparing,
    Working,
    Checking,
    Stopping,
    Done,
    Stopped,
    Failed,
}

struct Job {
    id: u64,
    pair: String,
    changes: Vec<Change>,
}

struct Inner {
    opt: Options,
    store: Store,
    settings: Mutex<Settings>,
    rc: Mutex<Option<Arc<Rclone>>>,
    pairs: Mutex<BTreeMap<String, PairState>>,
    watchers: Mutex<HashMap<String, RecommendedWatcher>>,
    /// 로컬이 바뀐 페어와 마지막으로 바뀐 때
    dirty: Mutex<HashMap<String, Instant>>,
    queue: Mutex<VecDeque<Job>>,
    wake: Condvar,
    run: Mutex<Option<RunView>>,
    stop: AtomicBool,
    closing: AtomicBool,
    next: AtomicU64,
    emit: Emit,
}

#[derive(Clone)]
pub struct Engine(Arc<Inner>);

fn now_ms() -> i64 {
    chrono::Utc::now().timestamp_millis()
}

impl Engine {
    pub fn new(opt: Options, emit: impl Fn(&str, Value) + Send + Sync + 'static) -> Res<Self> {
        let store = Store::new(opt.home.clone())?;
        let engine = Engine(Arc::new(Inner {
            settings: Mutex::new(store.settings()), store, opt,
            rc: Mutex::new(None), pairs: Default::default(), watchers: Default::default(), dirty: Default::default(),
            queue: Default::default(), wake: Condvar::new(), run: Mutex::new(None), stop: AtomicBool::new(false),
            closing: AtomicBool::new(false), next: AtomicU64::new(1), emit: Box::new(emit),
        }));
        engine.reload_pairs()?;
        let e = engine.clone();
        std::thread::spawn(move || e.work());
        Ok(engine)
    }

    /// 지켜보기 시작: 로컬 변화는 바로, 드라이브는 몇 분마다.
    pub fn watch(&self) {
        let e = self.clone();
        std::thread::spawn(move || {
            e.refresh_all();
            let mut last = Instant::now();
            while !e.0.closing.load(SeqCst) {
                std::thread::sleep(Duration::from_millis(300));
                e.ensure_watchers();
                // 저장 중인 파일이 잠잠해지면 읽는다.
                let quiet: Vec<String> = {
                    let mut dirty = e.0.dirty.lock().unwrap();
                    let ready: Vec<String> = dirty.iter().filter(|(_, t)| t.elapsed() > Duration::from_millis(1200)).map(|(n, _)| n.clone()).collect();
                    for n in &ready {
                        dirty.remove(n);
                    }
                    ready
                };
                for name in quiet {
                    if !e.is_running(&name) {
                        let _ = e.refresh(&name, false);
                    }
                }
                let every = Duration::from_secs(e.0.settings.lock().unwrap().check_minutes.max(1) * 60);
                if last.elapsed() > every {
                    e.refresh_all();
                    last = Instant::now();
                }
            }
        });
    }

    fn ensure_watchers(&self) {
        let roots: Vec<(String, String)> = self.0.pairs.lock().unwrap().values().map(|p| (p.pair.name.clone(), p.pair.local.clone())).collect();
        let mut watchers = self.0.watchers.lock().unwrap();
        watchers.retain(|n, _| roots.iter().any(|(r, _)| r == n));
        for (name, root) in roots {
            if watchers.contains_key(&name) || !Path::new(&root).is_dir() {
                continue;
            }
            let (weak, n) = (Arc::downgrade(&self.0), name.clone());
            let watcher = notify::recommended_watcher(move |event: notify::Result<notify::Event>| {
                if matches!(&event, Ok(e) if e.kind.is_access()) {
                    return;
                }
                if let Some(inner) = weak.upgrade() {
                    inner.dirty.lock().unwrap().insert(n.clone(), Instant::now());
                }
            });
            if let Ok(mut w) = watcher {
                if w.watch(Path::new(&root), RecursiveMode::Recursive).is_ok() {
                    watchers.insert(name, w);
                }
            }
        }
    }

    pub fn close(&self) {
        self.0.closing.store(true, SeqCst);
        self.0.stop.store(true, SeqCst);
        self.0.wake.notify_all();
        // 복사 중이면 rclone이 임시 파일을 지울 시간을 준다.
        for _ in 0..100 {
            if !self.busy() {
                break;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        if let Some(rc) = self.0.rc.lock().unwrap().take() {
            rc.quit();
        }
    }

    pub fn rc(&self) -> Res<Arc<Rclone>> {
        let mut slot = self.0.rc.lock().unwrap();
        if let Some(rc) = slot.as_ref().filter(|rc| rc.alive()) {
            return Ok(rc.clone());
        }
        let rc = Arc::new(Rclone::start(&self.0.opt.env)?);
        *slot = Some(rc.clone());
        Ok(rc)
    }

    // ── 페어 ────────────────────────────────────────────

    pub fn reload_pairs(&self) -> Res<()> {
        let found = self.0.store.pairs()?;
        let mut pairs = self.0.pairs.lock().unwrap();
        pairs.retain(|n, s| found.iter().any(|p| &p.name == n && *p == s.pair));
        for pair in found {
            if !pairs.contains_key(&pair.name) {
                self.0.watchers.lock().unwrap().remove(&pair.name);
                let snap = self.0.store.snapshot(&pair);
                let plan = plan::make(&snap.local, &snap.remote, &snap.base, self.policy(&pair.name));
                pairs.insert(pair.name.clone(), PairState {
                    pair, snap, plan, checking: false, error: None, rev: self.0.next.fetch_add(1, SeqCst), reading: Default::default(),
                });
            }
        }
        Ok(())
    }

    fn policy(&self, name: &str) -> OnDelete {
        self.0.settings.lock().unwrap().on_delete.get(name).copied().unwrap_or_default()
    }

    pub fn set_policy(&self, name: &str, policy: OnDelete) -> Res<()> {
        {
            let mut s = self.0.settings.lock().unwrap();
            s.on_delete.insert(name.into(), policy);
            self.0.store.save_settings(&s)?;
        }
        self.with_pair(name, |p| p.replan(policy, self.0.next.fetch_add(1, SeqCst)))?;
        self.changed();
        Ok(())
    }

    pub fn save_pair(&self, name: &str, local: &str, remote: &str) -> Res<()> {
        let name = name.trim();
        if name.is_empty() || !name.chars().all(|c| c.is_alphanumeric() || "_-.".contains(c)) {
            return Err(Error::new("이름에는 글자, 숫자, _ - . 만 쓸 수 있습니다."));
        }
        if !is_disk(local) || !Path::new(local).is_dir() {
            return Err(Error::new(format!("로컬 폴더가 없습니다: {local}")));
        }
        if is_disk(remote) && !self.0.opt.delete_without_trash || !remote.contains(':') {
            return Err(Error::new("드라이브 폴더를 골라 주세요."));
        }
        if self.is_running(name) {
            return Err(Error::new("지금 복사 중인 폴더입니다. 끝난 뒤 바꿔 주세요."));
        }
        self.0.store.save_pair(name, local.trim_end_matches('\\'), remote.trim_end_matches('/'), None)?;
        self.reload_pairs()?;
        self.changed();
        self.refresh_soon(name);
        Ok(())
    }

    pub fn remove_pair(&self, name: &str) -> Res<()> {
        if self.is_running(name) {
            return Err(Error::new("지금 복사 중인 폴더입니다. 끝난 뒤 지워 주세요."));
        }
        self.0.store.remove_pair(name)?;
        self.reload_pairs()?;
        self.changed();
        Ok(())
    }

    fn with_pair<T>(&self, name: &str, f: impl FnOnce(&mut PairState) -> T) -> Res<T> {
        let mut pairs = self.0.pairs.lock().unwrap();
        pairs.get_mut(name).map(f).ok_or_else(|| Error::new(format!("'{name}' 폴더가 등록되어 있지 않습니다.")))
    }

    pub fn pairs(&self) -> Vec<PairView> {
        let pairs = self.0.pairs.lock().unwrap();
        pairs.values().map(|p| {
            let mut counts: BTreeMap<Kind, Count> = BTreeMap::new();
            for c in &p.plan.changes {
                let n = counts.entry(c.kind).or_default();
                n.count += 1;
                n.bytes += c.size;
            }
            PairView {
                name: p.pair.name.clone(), local: p.pair.local.clone(), remote: p.pair.remote.clone(),
                on_delete: self.policy(&p.pair.name), checking: p.checking, error: p.error.clone(),
                checked_at: p.snap.checked_at, same: p.plan.same,
                files: Count { count: p.snap.local.len(), bytes: p.snap.local.values().map(|m| m.size).sum() },
                counts, dupes: p.snap.dupes.clone(), mass_delete: p.plan.mass_delete, rev: p.rev,
            }
        }).collect()
    }

    pub fn changes(&self, name: &str) -> Res<Vec<Change>> {
        self.with_pair(name, |p| p.plan.changes.clone())
    }

    pub fn settings(&self) -> Settings {
        self.0.settings.lock().unwrap().clone()
    }

    pub fn set_options(&self, check_minutes: u64, transfers: usize) -> Res<()> {
        let mut s = self.0.settings.lock().unwrap();
        (s.check_minutes, s.transfers) = (check_minutes.clamp(1, 1440), transfers.clamp(1, 16));
        self.0.store.save_settings(&s)
    }

    /// 파일의 로컬 경로와 드라이브 ID (있는 쪽만)
    pub fn locate(&self, name: &str, path: &str) -> Res<(Option<PathBuf>, Option<String>)> {
        self.with_pair(name, |p| {
            let local = p.snap.local.get(path).map(|m| on_disk(Path::new(&p.pair.local), m));
            (local, p.snap.remote.get(path).and_then(|m| m.id.clone()))
        })
    }

    pub fn history(&self, limit: usize) -> Vec<Value> {
        self.0.store.history(limit)
    }

    fn changed(&self) {
        (self.0.emit)("pairs", json!(self.pairs()));
    }

    // ── 다시 확인 ─────────────────────────────────────────

    pub fn refresh_all(&self) {
        let names: Vec<String> = self.0.pairs.lock().unwrap().keys().cloned().collect();
        for name in names {
            if !self.is_running(&name) {
                let _ = self.refresh(&name, true);
            }
        }
    }

    pub fn refresh_soon(&self, name: &str) {
        let (e, name) = (self.clone(), name.to_string());
        std::thread::spawn(move || e.refresh(&name, true));
    }

    /// 목록을 다시 읽고 할 일을 정한다. remote가 false면 로컬만 읽는다.
    pub fn refresh(&self, name: &str, remote: bool) -> Res<()> {
        let (pair, reading) = self.with_pair(name, |p| {
            p.checking = true;
            (p.pair.clone(), p.reading.clone())
        })?;
        let _one = reading.lock().unwrap();
        self.changed();
        let result = self.read(&pair, remote);
        let policy = self.policy(name);
        let rev = self.0.next.fetch_add(1, SeqCst);
        let saved = self.with_pair(name, |p| {
            p.checking = false;
            if p.pair != pair {
                return None; // 읽는 동안 폴더 설정이 바뀌었다.
            }
            match result {
                Err(e) => {
                    p.error = Some(e);
                    None
                }
                Ok((local, listed)) => {
                    p.error = None;
                    p.snap.local = local;
                    if let Some((index, dupes)) = listed {
                        p.snap.remote = index;
                        p.snap.dupes = dupes;
                        p.snap.checked_at = now_ms();
                    }
                    if p.snap.checked_at > 0 {
                        plan::update_base(&mut p.snap.base, &p.snap.local, &p.snap.remote);
                        p.replan(policy, rev);
                    }
                    Some(p.snap.clone())
                }
            }
        })?;
        self.changed();
        if let Some(snap) = saved {
            self.0.store.save_snapshot(name, &snap)?;
        }
        self.with_pair(name, |p| p.error.clone().map_or(Ok(()), Err))?
    }

    #[allow(clippy::type_complexity)]
    fn read(&self, pair: &Pair, remote: bool) -> Res<(crate::scan::Index, Option<(crate::scan::Index, Vec<String>)>)> {
        if !is_disk(&pair.local) {
            return Err(Error::new("앱에서는 로컬 폴더와 드라이브 폴더의 짝만 쓸 수 있습니다."));
        }
        let ignore = Ignore::new(&pair.ignore);
        let (local, listed) = std::thread::scope(|s| {
            let listed = remote.then(|| s.spawn(|| self.rc()?.list(&pair.remote)));
            (scan_local(Path::new(&pair.local), &ignore), listed.map(|t| t.join().unwrap()))
        });
        let known = self.with_pair(&pair.name, |p| !p.snap.base.is_empty())?;
        // 전에 맞춘 적이 있는데 폴더가 통째로 없으면 '모두 지움'이 아니라 연결 문제로 본다.
        let missing = |place: &str, path: &str| Error {
            message: format!("{place} 폴더를 찾을 수 없습니다: {path}"),
            hint: Some("폴더를 옮겼거나 이름을 바꿨다면 폴더 설정을 고쳐 주세요.".into()),
        };
        let local = match local? {
            None => return Err(missing("로컬", &pair.local)),
            Some(l) => l,
        };
        let listed = match listed {
            None => None,
            Some(r) => match r? {
                None if known => return Err(missing("드라이브", &pair.remote)),
                r => {
                    let items = r.unwrap_or_default().into_iter().filter(|m| !ignore.skips(&key(&m.path))).collect();
                    Some(plan::index_remote(items))
                }
            },
        };
        Ok((local, listed))
    }

    // ── 실행 ─────────────────────────────────────────────

    pub fn is_running(&self, name: &str) -> bool {
        self.busy() && self.0.run.lock().unwrap().as_ref().is_some_and(|r| r.pair == name)
    }

    pub fn busy(&self) -> bool {
        self.0.run.lock().unwrap().as_ref()
            .is_some_and(|r| matches!(r.phase, Phase::Preparing | Phase::Working | Phase::Checking | Phase::Stopping))
    }

    pub fn run_view(&self) -> Option<RunView> {
        self.0.run.lock().unwrap().clone()
    }

    /// 고른 일을 대기열에 넣는다. 지금 목록에 없는 일은 받지 않는다.
    pub fn start(&self, name: &str, chosen: Vec<Change>) -> Res<u64> {
        let changes = self.with_pair(name, |p| {
            let known: HashMap<&str, &Change> = p.plan.changes.iter().map(|c| (c.path.as_str(), c)).collect();
            chosen.into_iter().map(|c| {
                let k = known.get(c.path.as_str()).copied();
                match (k, c.kind) {
                    // 충돌은 사용자가 고른 방향으로 바꾼 것만 받는다.
                    (Some(k), Kind::UpdateRemote | Kind::UpdateLocal) if matches!(k.kind, Kind::Conflict | Kind::UpdateRemote | Kind::UpdateLocal) && k.remote_size.is_some() =>
                        Ok(Change { kind: c.kind, ..k.clone() }),
                    (Some(k), kind) if k.kind == kind && kind != Kind::Conflict => Ok(k.clone()),
                    _ => Err(Error::new(format!("목록이 바뀌었습니다. 다시 확인한 뒤 시작해 주세요: {}", c.path))),
                }
            }).collect::<Res<Vec<_>>>()
        })??;
        if changes.is_empty() {
            return Err(Error::new("고른 파일이 없습니다."));
        }
        let id = self.0.next.fetch_add(1, SeqCst);
        let mut queue = self.0.queue.lock().unwrap();
        if self.is_running(name) || queue.iter().any(|j| j.pair == name) {
            return Err(Error::new("이 폴더는 이미 맞추는 중입니다."));
        }
        queue.push_back(Job { id, pair: name.into(), changes });
        self.0.wake.notify_all();
        Ok(id)
    }

    pub fn stop(&self) {
        self.0.queue.lock().unwrap().clear();
        if self.busy() {
            self.0.stop.store(true, SeqCst);
            self.progress(|r| r.phase = Phase::Stopping);
        }
    }

    fn work(&self) {
        loop {
            let job = {
                let mut queue = self.0.queue.lock().unwrap();
                loop {
                    if self.0.closing.load(SeqCst) {
                        return;
                    }
                    if let Some(job) = queue.pop_front() {
                        self.0.stop.store(false, SeqCst);
                        *self.0.run.lock().unwrap() = Some(RunView {
                            id: job.id, pair: job.pair.clone(), phase: Phase::Preparing, files: job.changes.len(), files_done: 0,
                            bytes: job.changes.iter().filter(|c| copies(c.kind)).map(source_size).sum(), bytes_done: 0, speed: 0.0,
                            active: vec![], recent: vec![], failed: vec![], error: None, started_at: now_ms(), seconds: 0.0, share: 0.0,
                            waiting: queue.len(),
                        });
                        break job;
                    }
                    queue = self.0.wake.wait(queue).unwrap();
                }
            };
            self.progress(|_| {});
            if let Err(e) = self.run(&job) {
                self.progress(|r| {
                    r.error = Some(e);
                    r.phase = Phase::Failed;
                    r.active.clear();
                });
            }
            self.changed();
        }
    }

    /// 고치기만 한다. 화면에는 meter가 모아서 알린다.
    fn update(&self, f: impl FnOnce(&mut RunView)) {
        if let Some(r) = self.0.run.lock().unwrap().as_mut() {
            f(r);
            r.seconds = (now_ms() - r.started_at) as f64 / 1000.0;
            let bytes = r.bytes_done + r.active.iter().map(|a| a.bytes).sum::<u64>();
            r.share = (bytes + r.files_done as u64 * PER_FILE) as f64 / (r.bytes + r.files as u64 * PER_FILE).max(1) as f64;
            r.share = r.share.min(1.0);
        }
    }

    fn progress(&self, f: impl FnOnce(&mut RunView)) {
        self.update(f);
        if let Some(view) = self.run_view() {
            (self.0.emit)("run", json!(view));
        }
    }

    fn run(&self, job: &Job) -> Res<()> {
        let (pair, local, remote) = self.with_pair(&job.pair, |p| (p.pair.clone(), p.snap.local.clone(), p.snap.remote.clone()))?;
        let _lock = self.0.store.lock(&pair.name)?;
        let task = Task { engine: self, rc: self.rc()?, root: PathBuf::from(&pair.local), trash_fs: with_trash(&pair.remote), pair: &pair, local, remote };
        task.preflight(&job.changes)?;
        self.progress(|r| if r.phase == Phase::Preparing { r.phase = Phase::Working });

        let results: Mutex<Vec<Finished>> = Mutex::new(vec![]);
        let done = AtomicBool::new(false);
        std::thread::scope(|s| {
            s.spawn(|| task.meter(job.id, &done));
            // 옮기기와 이름 바꾸기를 먼저, 지우기는 복사가 다 끝난 뒤에.
            let stage = |k: Kind| match k {
                Kind::MoveRemote | Kind::MoveLocal | Kind::FixName => 0,
                Kind::DeleteRemote | Kind::DeleteLocal => 2,
                _ => 1,
            };
            let workers = self.0.settings.lock().unwrap().transfers.clamp(1, 16);
            for n in 0..3 {
                let todo = Mutex::new(job.changes.iter().filter(|c| stage(c.kind) == n).collect::<VecDeque<_>>());
                std::thread::scope(|s| {
                    for _ in 0..workers {
                        s.spawn(|| loop {
                            if self.0.stop.load(SeqCst) {
                                return;
                            }
                            let Some(c) = todo.lock().unwrap().pop_front() else { return };
                            let outcome = task.one(job.id, c);
                            if outcome.is_err() && self.0.stop.load(SeqCst) {
                                self.update(|r| r.active.retain(|a| a.path != c.path));
                                return; // 멈춰서 끝난 것은 실패가 아니다.
                            }
                            let f = Finished { path: c.path.clone(), to: c.to.clone(), kind: c.kind, size: source_size(c), error: outcome.err() };
                            results.lock().unwrap().push(f.clone());
                            self.update(|r| {
                                r.active.retain(|a| a.path != c.path);
                                r.files_done += 1;
                                if f.error.is_some() {
                                    r.failed.push(f);
                                } else {
                                    if copies(f.kind) {
                                        r.bytes_done += f.size;
                                    }
                                    r.recent.insert(0, f);
                                    r.recent.truncate(50);
                                }
                            });
                        });
                    }
                });
            }
            done.store(true, SeqCst);
        });

        let stopped = self.0.stop.load(SeqCst);
        let mut results = results.into_inner().unwrap();
        self.progress(|r| {
            r.phase = Phase::Checking;
            r.active.clear();
            r.speed = 0.0;
        });
        // 결과를 믿지 않고 양쪽 목록을 다시 읽어 확인한다.
        let checked = self.refresh(&pair.name, true);
        if checked.is_ok() {
            self.with_pair(&pair.name, |p| {
                for f in results.iter_mut().filter(|f| f.error.is_none()) {
                    if !settled(f, &p.snap) {
                        f.error = Some(Error::new("끝난 뒤 다시 확인했지만 양쪽이 맞지 않습니다."));
                    }
                }
            })?;
        }
        self.record(&pair, job, &results, stopped, checked.is_ok());
        self.progress(|r| {
            r.failed = results.iter().filter(|f| f.error.is_some()).cloned().collect();
            r.error = checked.err();
            r.phase = if stopped { Phase::Stopped } else { Phase::Done };
        });
        Ok(())
    }

    /// 명령어 rcm의 기록과 같은 모양으로 남긴다.
    fn record(&self, pair: &Pair, job: &Job, results: &[Finished], stopped: bool, checked: bool) {
        let ok = |kinds: &[Kind]| results.iter().filter(|f| f.error.is_none() && kinds.contains(&f.kind)).collect::<Vec<_>>();
        let (up, down) = (ok(&[Kind::Upload, Kind::UpdateRemote]), ok(&[Kind::Download, Kind::UpdateLocal]));
        let failed = results.iter().filter(|f| f.error.is_some());
        let started = self.0.run.lock().unwrap().as_ref().map_or(0, |r| r.started_at);
        let bad = failed.clone().count();
        let names = |list: Vec<&Finished>| list.iter().map(|f| json!([f.path, f.to])).collect::<Vec<_>>();
        let record = json!({
            "time": chrono::Local::now().format("%Y-%m-%dT%H:%M:%S").to_string(), "target": pair.name,
            "label_a": "로컬", "label_b": "드라이브", "a": pair.local, "b": pair.remote,
            "copied_to_b": up.len(), "bytes_to_b": up.iter().map(|f| f.size).sum::<u64>(),
            "copied_to_a": down.len(), "bytes_to_a": down.iter().map(|f| f.size).sum::<u64>(),
            "dirs_made": 0, "renamed": names(ok(&[Kind::FixName])),
            "errors": failed.map(|f| format!("{}: {}", f.path, f.error.as_ref().unwrap())).collect::<Vec<_>>(),
            "skipped_conflicts": 0, "stopped": stopped, "logs": [],
            "verify": if !checked { json!("확인하지 못함") } else if bad > 0 { json!(format!("확인 필요 {bad}")) } else { json!("ok") },
            "seconds": (now_ms() - started) / 1000, "planned": job.changes.len(), "app": true,
            "moved": names(ok(&[Kind::MoveLocal, Kind::MoveRemote])).len(),
            "trashed": ok(&[Kind::DeleteLocal, Kind::DeleteRemote]).len(),
            "files": results,
        });
        let _ = self.0.store.append_history(&record);
    }
}

impl PairState {
    fn replan(&mut self, policy: OnDelete, rev: u64) {
        let plan = plan::make(&self.snap.local, &self.snap.remote, &self.snap.base, policy);
        if plan.changes != self.plan.changes || plan.mass_delete != self.plan.mass_delete {
            self.rev = rev;
        }
        self.plan = plan;
    }
}

fn copies(kind: Kind) -> bool {
    matches!(kind, Kind::Upload | Kind::Download | Kind::UpdateRemote | Kind::UpdateLocal)
}

/// 실제로 전송할 크기
fn source_size(c: &Change) -> u64 {
    if c.kind == Kind::UpdateLocal { c.remote_size.unwrap_or(c.size) } else { c.size }
}

/// 다시 읽은 목록에서 일이 끝난 모습인지
fn settled(f: &Finished, s: &Snapshot) -> bool {
    let new = f.to.as_ref().unwrap_or(&f.path);
    let gone = |p: &String| !s.local.contains_key(p) && !s.remote.contains_key(p);
    match f.kind {
        Kind::DeleteLocal | Kind::DeleteRemote => gone(&f.path),
        _ => {
            let both = matches!((s.local.get(new), s.remote.get(new)), (Some(l), Some(r)) if l.size == r.size);
            both && (f.to.is_none() || gone(&f.path))
        }
    }
}

struct Task<'a> {
    engine: &'a Engine,
    rc: Arc<Rclone>,
    root: PathBuf,
    trash_fs: String,
    pair: &'a Pair,
    local: crate::scan::Index,
    remote: crate::scan::Index,
}

impl Task<'_> {
    fn preflight(&self, changes: &[Change]) -> Res<()> {
        if !self.root.is_dir() {
            return Err(Error::new(format!("로컬 폴더를 찾을 수 없습니다: {}", self.pair.local)));
        }
        let removes = changes.iter().any(|c| c.kind == Kind::DeleteRemote);
        if removes && !self.engine.0.opt.delete_without_trash && self.rc.kind(&self.pair.remote)? != "drive" {
            return Err(Error::new("휴지통이 있는 Google Drive에서만 지울 수 있습니다. 지울 파일을 빼고 다시 시작하세요."));
        }
        let need = |kinds: [Kind; 2]| changes.iter().filter(|c| kinds.contains(&c.kind)).map(source_size).sum::<u64>();
        let short = |place: &str, need: u64, free: Option<u64>| match free {
            Some(free) if need > 0 && need + SPACE_MARGIN > free => Err(Error::new(format!(
                "{place} 공간이 부족합니다. 필요한 공간 {:.1}GB, 남은 공간 {:.1}GB", need as f64 / GB, free as f64 / GB))),
            _ => Ok(()),
        };
        let up = need([Kind::Upload, Kind::UpdateRemote]);
        if up > 0 && !is_disk(&self.pair.remote) {
            short("드라이브", up, self.rc.about(&self.pair.remote).ok().and_then(|a| a.0))?;
        }
        short("로컬 디스크", need([Kind::Download, Kind::UpdateLocal]), disk_space(&self.root).map(|s| s.0))
    }

    fn l(&self, k: &str) -> Res<&Meta> {
        self.local.get(k).ok_or_else(|| Error::new("로컬 목록에 없는 파일입니다."))
    }

    fn r(&self, k: &str) -> Res<&Meta> {
        self.remote.get(k).ok_or_else(|| Error::new("드라이브 목록에 없는 파일입니다."))
    }

    /// 확인한 뒤로 로컬 파일이 바뀌지 않았을 때만 그 경로를 돌려준다.
    fn untouched(&self, m: &Meta) -> Res<PathBuf> {
        let path = on_disk(&self.root, m);
        let now = std::fs::metadata(&path)?;
        let mtime = now.modified()?.duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_millis() as i64);
        if now.len() != m.size || mtime != m.mtime {
            return Err(Error::new("확인한 뒤에 로컬 파일이 바뀌어 건드리지 않았습니다."));
        }
        Ok(path)
    }

    fn one(&self, run: u64, c: &Change) -> Res<()> {
        match c.kind {
            Kind::Upload | Kind::UpdateRemote => {
                let mut src = self.l(&c.path)?.path.clone();
                if let Some(to) = &c.to {
                    self.move_local(self.l(&c.path)?, to)?;
                    src = to.clone();
                }
                if c.kind == Kind::UpdateRemote {
                    let seen = self.r(&c.path)?;
                    let now = self.rc.stat(&self.pair.remote, &seen.path)?;
                    if now.map(|m| m.size) != Some(seen.size) {
                        return Err(Error::new("확인한 뒤에 드라이브 파일이 바뀌어 건드리지 않았습니다."));
                    }
                    // 드라이브의 원래 이름(유니코드 형태)을 써야 같은 파일을 덮어쓴다. 예전 내용은 드라이브의 버전 기록에 남는다.
                    return self.copy(run, c, true, &src, &seen.path, false);
                }
                self.copy(run, c, true, &src, &src, true)
            }
            Kind::Download => {
                let mut src = self.r(&c.path)?.path.clone();
                if let Some(to) = &c.to {
                    self.move_remote(&src, to)?;
                    src = to.clone();
                }
                self.copy(run, c, false, &src, &src, true)
            }
            Kind::UpdateLocal => {
                // 옆에 다 내려받은 뒤에 바꿔 끼운다. 중간에 멈춰도 예전 파일이 제자리에 남는다.
                let l = self.l(&c.path)?;
                self.untouched(l)?;
                let temp = format!("{}{TEMP_SUFFIX}", l.path);
                let temp_disk = PathBuf::from(format!("{}{TEMP_SUFFIX}", on_disk(&self.root, l).display()));
                let swapped = self.copy(run, c, false, &self.r(&c.path)?.path, &temp, false).and_then(|_| {
                    let path = self.untouched(l)?;
                    self.discard(&path)?;
                    Ok(std::fs::rename(&temp_disk, path)?)
                });
                if swapped.is_err() && on_disk(&self.root, l).exists() {
                    let _ = std::fs::remove_file(&temp_disk);
                }
                swapped
            }
            Kind::MoveLocal => self.move_local(self.l(&c.path)?, self.to(c)?),
            Kind::MoveRemote => self.move_remote(&self.r(&c.path)?.path, self.to(c)?),
            Kind::FixName => {
                let (to, l) = (self.to(c)?, self.l(&c.path)?);
                self.move_remote(&self.r(&c.path)?.path, to)?;
                self.move_local(l, to).inspect_err(|_| {
                    let _ = self.move_remote(to, &self.r(&c.path).unwrap().path); // 한쪽만 바뀐 채로 두지 않는다.
                })
            }
            Kind::DeleteRemote => {
                // 로컬에 없는 것을 직접 다시 확인한다. 상위 드라이브가 빠진 경우는 preflight가 막는다.
                if self.root.join(c.path.replace('/', "\\")).exists() {
                    return Err(Error::new("로컬에 다시 생긴 파일이라 지우지 않았습니다."));
                }
                let seen = self.r(&c.path)?;
                match self.rc.stat(&self.pair.remote, &seen.path)? {
                    None => Ok(()),
                    Some(now) if now.size == seen.size && now.mtime == seen.mtime => self.rc
                        .call("operations/deletefile", json!({"fs": self.trash_fs, "remote": seen.path})).map(|_| ()),
                    Some(_) => Err(Error::new("확인한 뒤에 드라이브 파일이 바뀌어 지우지 않았습니다.")),
                }
            }
            Kind::DeleteLocal => {
                let l = self.l(&c.path)?;
                if self.rc.stat(&self.pair.remote, &l.path)?.is_some() {
                    return Err(Error::new("드라이브에 다시 생긴 파일이라 지우지 않았습니다."));
                }
                self.discard(&self.untouched(l)?)
            }
            Kind::Conflict => Err(Error::new("어느 쪽을 쓸지 먼저 골라 주세요.")),
        }
    }

    /// 로컬 파일은 언제나 휴지통으로 보낸다.
    fn discard(&self, path: &Path) -> Res<()> {
        match &self.engine.0.opt.trash_dir {
            Some(dir) => Ok(std::fs::rename(path, dir.join(path.file_name().unwrap_or_default()))?),
            None => trash::delete(path).map_err(|e| Error::new(format!("휴지통으로 보내지 못했습니다: {e}"))),
        }
    }

    fn to<'c>(&self, c: &'c Change) -> Res<&'c String> {
        c.to.as_ref().ok_or_else(|| Error::new("옮길 곳이 없습니다."))
    }

    fn move_local(&self, m: &Meta, to: &str) -> Res<()> {
        let (src, dst) = (self.untouched(m)?, self.root.join(to.replace('/', "\\")));
        if to.contains([':', '*', '?', '"', '<', '>', '|']) {
            return Err(Error::new("Windows에서 쓸 수 없는 글자가 이름에 있어 옮기지 못했습니다."));
        }
        if dst.exists() && !src.to_string_lossy().eq_ignore_ascii_case(&dst.to_string_lossy()) {
            return Err(Error::new("같은 이름의 로컬 파일이 이미 있어 건너뛰었습니다."));
        }
        if let Some(dir) = dst.parent() {
            std::fs::create_dir_all(dir)?;
        }
        std::fs::rename(src, dst)?;
        Ok(())
    }

    fn move_remote(&self, from: &str, to: &str) -> Res<()> {
        let fs = &self.pair.remote;
        if self.rc.stat(fs, to)?.is_some() {
            return Err(Error::new("같은 이름의 드라이브 파일이 이미 있어 건너뛰었습니다."));
        }
        self.rc.call("operations/movefile", json!({"srcFs": fs, "srcRemote": from, "dstFs": fs, "dstRemote": to})).map(|_| ())
    }

    fn copy(&self, run: u64, c: &Change, up: bool, src: &str, dst: &str, keep_existing: bool) -> Res<()> {
        self.engine.update(|r| r.active.push(Active { path: c.path.clone(), kind: c.kind, size: source_size(c), bytes: 0, speed: 0.0 }));
        let mut last = Ok(());
        for attempt in 0..3 {
            if attempt > 0 {
                std::thread::sleep(Duration::from_secs(2 * attempt));
            }
            last = self.copy_once(run, c, up, src, dst, keep_existing);
            match &last {
                Err(e) if !e.is_permanent() && !self.engine.0.stop.load(SeqCst) => continue,
                _ => break,
            }
        }
        last
    }

    fn copy_once(&self, run: u64, c: &Change, up: bool, src: &str, dst: &str, keep_existing: bool) -> Res<()> {
        let (from, into) = if up { (&self.pair.local, &self.pair.remote) } else { (&self.pair.remote, &self.pair.local) };
        let small = source_size(c) < SMALL;
        let started = self.rc.call("operations/copyfile", json!({
            "srcFs": from, "srcRemote": src, "dstFs": into, "dstRemote": dst,
            "_config": {"IgnoreExisting": keep_existing}, "_async": !small, "_group": format!("rcm{run}/{}", c.path),
        }))?;
        if small {
            return Ok(());
        }
        let id = started["jobid"].clone();
        let (mut wait, mut asked) = (15, false);
        loop {
            let s = self.rc.call("job/status", json!({"jobid": id}))?;
            if s["finished"] == true {
                return if s["success"] == true { Ok(()) } else { Err(Error::new(s["error"].as_str().unwrap_or("복사하지 못했습니다."))) };
            }
            if self.engine.0.stop.load(SeqCst) && !asked {
                asked = true;
                self.rc.call("job/stop", json!({"jobid": id}))?;
            }
            std::thread::sleep(Duration::from_millis(wait));
            wait = (wait * 2).min(200);
        }
    }

    /// 전송 중인 파일의 진행 상황을 읽어 화면에 알린다.
    fn meter(&self, run: u64, done: &AtomicBool) {
        let prefix = format!("rcm{run}/");
        let mut seen = VecDeque::from([(Instant::now(), 0u64)]);
        while !done.load(SeqCst) {
            std::thread::sleep(Duration::from_millis(300));
            let Ok(stats) = self.rc.call("core/stats", json!({})) else { continue };
            let moving: HashMap<&str, (u64, f64)> = stats["transferring"].as_array().into_iter().flatten().filter_map(|t| {
                Some((t["group"].as_str()?.strip_prefix(&prefix)?, (t["bytes"].as_u64()?, t["speed"].as_f64().unwrap_or(0.0))))
            }).collect();
            self.engine.progress(|r| {
                for a in r.active.iter_mut() {
                    if let Some(&(bytes, speed)) = moving.get(a.path.as_str()) {
                        (a.bytes, a.speed) = (bytes.min(a.size), speed);
                    }
                }
                // 최근 5초 동안 옮긴 양으로 속도를 구한다.
                let total = r.bytes_done + r.active.iter().map(|a| a.bytes).sum::<u64>();
                seen.push_back((Instant::now(), total));
                while seen.len() > 2 && seen[0].0.elapsed() > Duration::from_secs(5) {
                    seen.pop_front();
                }
                let (t, first) = seen[0];
                r.speed = total.saturating_sub(first) as f64 / t.elapsed().as_secs_f64().max(0.3);
            });
        }
    }
}

/// (남은 공간, 전체 공간)
pub fn disk_space(path: &Path) -> Option<(u64, u64)> {
    use std::os::windows::ffi::OsStrExt;
    let wide: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
    let (mut free, mut total) = (0u64, 0u64);
    let ok = unsafe {
        windows_sys::Win32::Storage::FileSystem::GetDiskFreeSpaceExW(wide.as_ptr(), &mut free, &mut total, std::ptr::null_mut())
    };
    (ok != 0).then_some((free, total))
}
