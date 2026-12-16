use chrono::Utc;
use futures_util::{SinkExt, StreamExt};
use reqwest::Client;
use serde::Serialize;
use serde_json::Value;
use std::collections::HashMap;
use std::fs::OpenOptions;
use std::io::Write;
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::sync::Mutex;
use tokio_tungstenite::{connect_async, tungstenite::Message};

#[derive(Clone, Debug)]
struct Game {
    slug: String,
    sport: String,
    team0: String, // Polymarket outcome[0] (e.g. "Spurs", "Hurricanes")
    team1: String, // Polymarket outcome[1] (e.g. "Cavaliers", "Blue Jackets")
    token0: String,
    token1: String,
    kalshi_ticker0: Option<String>,
    start: String,
}

#[derive(Clone, Debug, Default, Serialize)]
struct Quote {
    ts_ms: i64,
    prob: f64, // probability of team0 winning (no-vig or mid)
    bid: Option<f64>,
    ask: Option<f64>,
    bid_sz: Option<f64>,
    ask_sz: Option<f64>,
    rtt_ms: f64,
    parse_us: u64,
}

#[derive(Serialize)]
struct EventRow {
    ts_ms: i64,
    game: String,
    sport: String,
    venue: String,
    prob: f64,
    prev_prob: Option<f64>,
    delta_cents: f64,
    bid: Option<f64>,
    ask: Option<f64>,
    bid_sz: Option<f64>,
    ask_sz: Option<f64>,
    rtt_ms: f64,
    parse_us: u64,
    ws_lag_ms: Option<i64>,
    pm_bid: Option<f64>,
    pm_ask: Option<f64>,
    pm_mid: Option<f64>,
    pm_age_ms: Option<i64>,
    others: HashMap<String, f64>,
}

struct SharedState {
    // game_slug -> venue -> Quote
    quotes: HashMap<String, HashMap<String, Quote>>,
    // stats: venue -> (count, rtt_sum, parse_us_sum, moves)
    stats: HashMap<String, (u64, f64, u64, u64)>,
    pm_ws_msgs: u64,
    pm_ws_parse_us_sum: u64,
    pm_ws_lag_samples: Vec<i64>,
    clob_rtts: Vec<f64>,
    log_file: std::fs::File,
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64
}

fn norm(s: &str) -> String {
    s.to_lowercase()
        .replace('.', "")
        .replace("utah mammoth", "utah")
        .replace("utah hockey club", "utah")
        .replace("utah hc", "utah")
}

fn team_matches(full_name: &str, mascot: &str) -> bool {
    let f = norm(full_name);
    let m = norm(mascot);
    if m == "utah" {
        return f.contains("utah");
    }
    f.contains(&m)
}

fn novig_prob(d0: f64, d1: f64) -> Option<f64> {
    if d0 <= 1.0 || d1 <= 1.0 {
        return None;
    }
    let p0 = 1.0 / d0;
    let p1 = 1.0 / d1;
    let sum = p0 + p1;
    if sum <= 0.0 {
        return None;
    }
    Some(p0 / sum)
}

async fn discover_games(client: &Client) -> Vec<Game> {
    let mut games = Vec::new();
    let date_filter = std::env::var("PM_DATE").unwrap_or_else(|_| "2026-12-15".to_string());
    for sport in ["nba", "nhl"] {
        let url = format!(
            "https://gamma-api.polymarket.com/events?tag_slug={}&active=true&closed=false&limit=100",
            sport
        );
        let Ok(resp) = client.get(&url).send().await else {
            continue;
        };
        let Ok(arr) = resp.json::<Vec<Value>>().await else {
            continue;
        };
        for e in arr {
            let slug = e.get("slug").and_then(|v| v.as_str()).unwrap_or("");
            let title = e.get("title").and_then(|v| v.as_str()).unwrap_or("");
            if !slug.contains(&date_filter) || !title.contains("vs.") {
                continue;
            }
            let Some(markets) = e.get("markets").and_then(|v| v.as_array()) else {
                continue;
            };
            let ml = markets
                .iter()
                .find(|m| {
                    m.get("question").and_then(|v| v.as_str()) == Some(title)
                        || m.get("sportsMarketType").and_then(|v| v.as_str()) == Some("moneyline")
                })
                .or_else(|| markets.first());
            let Some(ml) = ml else { continue };
            let outs: Vec<String> = ml
                .get("outcomes")
                .and_then(|v| v.as_str())
                .and_then(|s| serde_json::from_str(s).ok())
                .unwrap_or_default();
            let toks: Vec<String> = ml
                .get("clobTokenIds")
                .and_then(|v| v.as_str())
                .and_then(|s| serde_json::from_str(s).ok())
                .unwrap_or_default();
            if outs.len() >= 2 && toks.len() >= 2 {
                let start = e
                    .get("startTime")
                    .or_else(|| e.get("eventDate"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                games.push(Game {
                    slug: slug.to_string(),
                    sport: sport.to_string(),
                    team0: outs[0].clone(),
                    team1: outs[1].clone(),
                    token0: toks[0].clone(),
                    token1: toks[1].clone(),
                    kalshi_ticker0: None,
                    start,
                });
            }
        }
    }

    // Match Kalshi tickers for the same date
    for (series, sport) in [("KXNBAGAME", "nba"), ("KXNHLGAME", "nhl")] {
        let url = format!(
            "https://api.elections.kalshi.com/trade-api/v2/markets?series_ticker={}&status=open&limit=200",
            series
        );
        if let Ok(resp) = client.get(&url).send().await {
            if let Ok(val) = resp.json::<Value>().await {
                if let Some(ms) = val.get("markets").and_then(|v| v.as_array()) {
                    for m in ms {
                        let ticker = m.get("ticker").and_then(|v| v.as_str()).unwrap_or("");
                        if !ticker.contains("26DEC15") && !ticker.contains("26DEC16") {
                            continue;
                        }
                        let title = m.get("title").and_then(|v| v.as_str()).unwrap_or("");
                        let sub = m.get("yes_sub_title").and_then(|v| v.as_str()).unwrap_or("");
                        for g in games.iter_mut().filter(|g| g.sport == sport) {
                            let both = (team_matches(title, &g.team0) || ticker_city_match(ticker, &g.slug))
                                && (team_matches(title, &g.team1) || ticker_city_match(ticker, &g.slug));
                            if both && (team_matches(sub, &g.team0) || ticker_team0_match(ticker, &g.slug)) {
                                g.kalshi_ticker0 = Some(ticker.to_string());
                            }
                        }
                    }
                }
            }
        }
    }

    games
}

fn slug_codes(slug: &str) -> Option<(String, String)> {
    // e.g. nba-sas-cle-2026-12-15 -> (sas, cle)
    let parts: Vec<&str> = slug.split('-').collect();
    if parts.len() >= 3 {
        Some((parts[1].to_uppercase(), parts[2].to_uppercase()))
    } else {
        None
    }
}

fn norm_code(c: &str) -> &str {
    match c {
        "CAL" => "CGY",
        "UTAH" => "UTA",
        "LA" | "LAK" => "LA",
        _ => c,
    }
}

fn ticker_city_match(ticker: &str, slug: &str) -> bool {
    let Some((c0, c1)) = slug_codes(slug) else {
        return false;
    };
    let t = ticker.to_uppercase();
    let a = norm_code(&c0);
    let b = norm_code(&c1);
    (t.contains(a) || t.contains(&c0)) && (t.contains(b) || t.contains(&c1))
}

fn ticker_team0_match(ticker: &str, slug: &str) -> bool {
    let Some((c0, _)) = slug_codes(slug) else {
        return false;
    };
    let suffix = ticker.rsplit('-').next().unwrap_or("").to_uppercase();
    suffix == c0 || suffix == norm_code(&c0) || (c0 == "LAK" && suffix == "LA")
}

async fn record_quote(
    state: &Arc<Mutex<SharedState>>,
    game: &Game,
    venue: &str,
    q: Quote,
    ws_lag_ms: Option<i64>,
    min_delta: f64,
) {
    let mut st = state.lock().await;
    let entry = st.stats.entry(venue.to_string()).or_insert((0, 0.0, 0, 0));
    entry.0 += 1;
    entry.1 += q.rtt_ms;
    entry.2 += q.parse_us;

    let prev = st
        .quotes
        .get(&game.slug)
        .and_then(|m| m.get(venue))
        .cloned();

    let changed = match &prev {
        None => true,
        Some(p) => {
            (q.prob - p.prob).abs() >= min_delta
                || q.bid != p.bid
                || q.ask != p.ask
        }
    };

    st.quotes
        .entry(game.slug.clone())
        .or_default()
        .insert(venue.to_string(), q.clone());

    if !changed {
        return;
    }
    let prev_prob = prev.as_ref().map(|p| p.prob);
    let delta_cents = prev_prob.map(|p| (q.prob - p) * 100.0).unwrap_or(0.0);

    if prev.is_some() {
        if let Some(e) = st.stats.get_mut(venue) {
            e.3 += 1;
        }
    }

    let mut others = HashMap::new();
    let mut pm_bid = None;
    let mut pm_ask = None;
    let mut pm_mid = None;
    let mut pm_age_ms = None;

    if let Some(gmap) = st.quotes.get(&game.slug) {
        for (v, oq) in gmap {
            if v == "polymarket" {
                pm_bid = oq.bid;
                pm_ask = oq.ask;
                pm_mid = Some(oq.prob);
                pm_age_ms = Some(q.ts_ms - oq.ts_ms);
            }
            if v != venue {
                others.insert(v.clone(), (oq.prob * 10000.0).round() / 10000.0);
            }
        }
    }

    let row = EventRow {
        ts_ms: q.ts_ms,
        game: game.slug.clone(),
        sport: game.sport.clone(),
        venue: venue.to_string(),
        prob: (q.prob * 10000.0).round() / 10000.0,
        prev_prob: prev_prob.map(|p| (p * 10000.0).round() / 10000.0),
        delta_cents: (delta_cents * 100.0).round() / 100.0,
        bid: q.bid,
        ask: q.ask,
        bid_sz: q.bid_sz,
        ask_sz: q.ask_sz,
        rtt_ms: (q.rtt_ms * 10.0).round() / 10.0,
        parse_us: q.parse_us,
        ws_lag_ms,
        pm_bid,
        pm_ask,
        pm_mid,
        pm_age_ms,
        others,
    };

    if let Ok(line) = serde_json::to_string(&row) {
        let _ = writeln!(st.log_file, "{}", line);
        let _ = st.log_file.flush();
    }

    if prev.is_some() && delta_cents.abs() >= 0.25 {
        println!(
            "[{}] MOVE {:10} {:24} {:+.2}c -> {:.4} (pm={:?}/{:?}, rtt={:.1}ms, parse={}us)",
            Utc::now().format("%H:%M:%S%.3f"),
            venue,
            game.slug,
            delta_cents,
            q.prob,
            pm_bid,
            pm_ask,
            q.rtt_ms,
            q.parse_us
        );
    }
}

async fn run_pm_ws(games: Vec<Game>, state: Arc<Mutex<SharedState>>) {
    let mut tok_to_game: HashMap<String, (Game, bool)> = HashMap::new();
    let mut asset_ids = Vec::new();
    for g in &games {
        tok_to_game.insert(g.token0.clone(), (g.clone(), true));
        tok_to_game.insert(g.token1.clone(), (g.clone(), false));
        asset_ids.push(g.token0.clone());
        asset_ids.push(g.token1.clone());
    }

    // Track full top-of-book per token0
    let mut books: HashMap<String, (Option<f64>, Option<f64>, Option<f64>, Option<f64>)> =
        HashMap::new();

    loop {
        let url = "wss://ws-subscriptions-clob.polymarket.com/ws/market";
        let conn = connect_async(url).await;
        let Ok((ws, _)) = conn else {
            eprintln!("PM WS connect failed, retrying...");
            tokio::time::sleep(Duration::from_secs(2)).await;
            continue;
        };
        println!("[{}] PM WS connected ({} tokens)", Utc::now().format("%H:%M:%S"), asset_ids.len());
        let (mut write, mut read) = ws.split();
        let sub = serde_json::json!({
            "assets_ids": asset_ids,
            "type": "market"
        });
        if write.send(Message::Text(sub.to_string().into())).await.is_err() {
            tokio::time::sleep(Duration::from_secs(2)).await;
            continue;
        }

        let mut ping_iv = tokio::time::interval(Duration::from_secs(10));
        loop {
            tokio::select! {
                _ = ping_iv.tick() => {
                    if write.send(Message::Text("PING".into())).await.is_err() {
                        break;
                    }
                }
                msg = read.next() => {
                    let Some(Ok(m)) = msg else { break };
                    let txt = match m {
                        Message::Text(t) => t,
                        Message::Ping(p) => { let _ = write.send(Message::Pong(p)).await; continue; }
                        _ => continue,
                    };
                    if txt == "PONG" || txt.is_empty() {
                        continue;
                    }
                    let t_parse = Instant::now();
                    let recv = now_ms();
                    let Ok(val) = serde_json::from_str::<Value>(&txt) else { continue };
                    let items: Vec<&Value> = if let Some(arr) = val.as_array() {
                        arr.iter().collect()
                    } else {
                        vec![&val]
                    };

                    for item in items {
                        let etype = item.get("event_type").and_then(|v| v.as_str()).unwrap_or("");
                        let srv_ts = item.get("timestamp").and_then(|v| {
                            v.as_str().and_then(|s| s.parse::<i64>().ok()).or_else(|| v.as_i64())
                        });
                        let ws_lag = srv_ts.map(|ts| recv - ts);

                        if etype == "book" {
                            let aid = item.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                            if let Some((game, is_tok0)) = tok_to_game.get(aid) {
                                if !*is_tok0 { continue; }
                                let mut best_bid: Option<(f64, f64)> = None;
                                if let Some(bids) = item.get("bids").and_then(|v| v.as_array()) {
                                    for b in bids {
                                        let p = b.get("price").and_then(|v| v.as_str()).and_then(|s| s.parse::<f64>().ok()).unwrap_or(0.0);
                                        let sz = b.get("size").and_then(|v| v.as_str()).and_then(|s| s.parse::<f64>().ok()).unwrap_or(0.0);
                                        if sz > 0.0 && best_bid.map(|bb| p > bb.0).unwrap_or(true) {
                                            best_bid = Some((p, sz));
                                        }
                                    }
                                }
                                let mut best_ask: Option<(f64, f64)> = None;
                                if let Some(asks) = item.get("asks").and_then(|v| v.as_array()) {
                                    for a in asks {
                                        let p = a.get("price").and_then(|v| v.as_str()).and_then(|s| s.parse::<f64>().ok()).unwrap_or(1.0);
                                        let sz = a.get("size").and_then(|v| v.as_str()).and_then(|s| s.parse::<f64>().ok()).unwrap_or(0.0);
                                        if sz > 0.0 && best_ask.map(|ba| p < ba.0).unwrap_or(true) {
                                            best_ask = Some((p, sz));
                                        }
                                    }
                                }
                                let parse_us = t_parse.elapsed().as_micros() as u64;
                                if let (Some(bb), Some(ba)) = (best_bid, best_ask) {
                                    books.insert(game.slug.clone(), (Some(bb.0), Some(ba.0), Some(bb.1), Some(ba.1)));
                                    let q = Quote {
                                        ts_ms: recv,
                                        prob: (bb.0 + ba.0) / 2.0,
                                        bid: Some(bb.0),
                                        ask: Some(ba.0),
                                        bid_sz: Some(bb.1),
                                        ask_sz: Some(ba.1),
                                        rtt_ms: 0.0,
                                        parse_us,
                                    };
                                    {
                                        let mut st = state.lock().await;
                                        st.pm_ws_msgs += 1;
                                        st.pm_ws_parse_us_sum += parse_us;
                                        if let Some(l) = ws_lag {
                                            if l >= -5000 && l <= 60000 { st.pm_ws_lag_samples.push(l); }
                                        }
                                    }
                                    record_quote(&state, game, "polymarket", q, ws_lag, 0.0005).await;
                                }
                            }
                        } else if etype == "price_change" {
                            if let Some(pcs) = item.get("price_changes").and_then(|v| v.as_array()) {
                                for pc in pcs {
                                    let aid = pc.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                                    let Some((game, is_tok0)) = tok_to_game.get(aid) else { continue };
                                    if !*is_tok0 { continue; }
                                    let bb = pc.get("best_bid").and_then(|v| v.as_str()).and_then(|s| s.parse::<f64>().ok());
                                    let ba = pc.get("best_ask").and_then(|v| v.as_str()).and_then(|s| s.parse::<f64>().ok());
                                    let parse_us = t_parse.elapsed().as_micros() as u64;
                                    {
                                        let mut st = state.lock().await;
                                        st.pm_ws_msgs += 1;
                                        st.pm_ws_parse_us_sum += parse_us;
                                        if let Some(l) = ws_lag {
                                            if l >= -5000 && l <= 60000 { st.pm_ws_lag_samples.push(l); }
                                        }
                                    }
                                    if let (Some(b), Some(a)) = (bb, ba) {
                                        let entry = books.entry(game.slug.clone()).or_insert((None, None, None, None));
                                        if entry.0 != Some(b) || entry.1 != Some(a) {
                                            entry.0 = Some(b);
                                            entry.1 = Some(a);
                                            let q = Quote {
                                                ts_ms: recv,
                                                prob: (b + a) / 2.0,
                                                bid: Some(b),
                                                ask: Some(a),
                                                bid_sz: entry.2,
                                                ask_sz: entry.3,
                                                rtt_ms: 0.0,
                                                parse_us,
                                            };
                                            record_quote(&state, game, "polymarket", q, ws_lag, 0.0005).await;
                                        }
                                    }
                                }
                            }
                        } else if etype == "best_bid_ask" {
                            let aid = item.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                            if let Some((game, is_tok0)) = tok_to_game.get(aid) {
                                if !*is_tok0 { continue; }
                                let bb = item.get("best_bid").and_then(|v| v.as_str()).and_then(|s| s.parse::<f64>().ok());
                                let ba = item.get("best_ask").and_then(|v| v.as_str()).and_then(|s| s.parse::<f64>().ok());
                                let parse_us = t_parse.elapsed().as_micros() as u64;
                                if let (Some(b), Some(a)) = (bb, ba) {
                                    let q = Quote {
                                        ts_ms: recv,
                                        prob: (b + a) / 2.0,
                                        bid: Some(b),
                                        ask: Some(a),
                                        bid_sz: None,
                                        ask_sz: None,
                                        rtt_ms: 0.0,
                                        parse_us,
                                    };
                                    record_quote(&state, game, "polymarket", q, ws_lag, 0.0005).await;
                                }
                            }
                        }
                    }
                }
            }
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
}

async fn run_fanduel(client: Client, games: Vec<Game>, state: Arc<Mutex<SharedState>>) {
    let mut iv = tokio::time::interval(Duration::from_millis(600));
    loop {
        iv.tick().await;
        for sport in ["nba", "nhl"] {
            let url = format!(
                "https://sbapi.nj.sportsbook.fanduel.com/api/content-managed-page?page=CUSTOM&customPageId={}&_ak=FhMFpcPWXMeyZxOx",
                sport
            );
            let t0 = Instant::now();
            let Ok(resp) = client.get(&url).send().await else { continue };
            let Ok(bytes) = resp.bytes().await else { continue };
            let rtt_ms = t0.elapsed().as_secs_f64() * 1000.0;
            let t_parse = Instant::now();
            let Ok(val) = serde_json::from_slice::<Value>(&bytes) else { continue };
            let Some(mkts) = val.pointer("/attachments/markets").and_then(|v| v.as_object()) else {
                continue;
            };
            let ts = now_ms();
            let mut updates = Vec::new();
            for m in mkts.values() {
                let mt = m.get("marketType").and_then(|v| v.as_str()).unwrap_or("");
                let mn = m.get("marketName").and_then(|v| v.as_str()).unwrap_or("");
                if (mt != "MONEY_LINE" && mt != "MONEY_LINE_2_WAY") || mn != "Moneyline" {
                    continue;
                }
                let Some(runners) = m.get("runners").and_then(|v| v.as_array()) else { continue };
                if runners.len() != 2 { continue; }
                let r0_name = runners[0].get("runnerName").and_then(|v| v.as_str()).unwrap_or("");
                let r1_name = runners[1].get("runnerName").and_then(|v| v.as_str()).unwrap_or("");
                let d0 = runners[0].pointer("/winRunnerOdds/trueOdds/decimalOdds/decimalOdds").and_then(|v| v.as_f64());
                let d1 = runners[1].pointer("/winRunnerOdds/trueOdds/decimalOdds/decimalOdds").and_then(|v| v.as_f64());
                let (Some(d0), Some(d1)) = (d0, d1) else { continue };

                for g in games.iter().filter(|g| g.sport == sport) {
                    if team_matches(r0_name, &g.team0) && team_matches(r1_name, &g.team1) {
                        if let Some(p) = novig_prob(d0, d1) {
                            updates.push((g.clone(), p));
                        }
                    } else if team_matches(r1_name, &g.team0) && team_matches(r0_name, &g.team1) {
                        if let Some(p) = novig_prob(d1, d0) {
                            updates.push((g.clone(), p));
                        }
                    }
                }
            }
            let parse_us = t_parse.elapsed().as_micros() as u64;
            for (g, p) in updates {
                record_quote(
                    &state,
                    &g,
                    "fanduel",
                    Quote { ts_ms: ts, prob: p, bid: None, ask: None, bid_sz: None, ask_sz: None, rtt_ms, parse_us },
                    None,
                    0.0008,
                )
                .await;
            }
        }
    }
}

async fn run_bovada(client: Client, games: Vec<Game>, state: Arc<Mutex<SharedState>>) {
    let mut iv = tokio::time::interval(Duration::from_millis(700));
    loop {
        iv.tick().await;
        for (sport, path) in [("nba", "basketball/nba"), ("nhl", "hockey/nhl")] {
            let url = format!(
                "https://www.bovada.lv/services/sports/event/coupon/events/A/description/{}?preMatchOnly=false&lang=en",
                path
            );
            let t0 = Instant::now();
            let Ok(resp) = client.get(&url).send().await else { continue };
            let Ok(bytes) = resp.bytes().await else { continue };
            let rtt_ms = t0.elapsed().as_secs_f64() * 1000.0;
            let t_parse = Instant::now();
            let Ok(arr) = serde_json::from_slice::<Vec<Value>>(&bytes) else { continue };
            let ts = now_ms();
            let mut updates = Vec::new();
            for group in arr {
                let Some(evs) = group.get("events").and_then(|v| v.as_array()) else { continue };
                for ev in evs {
                    let Some(dgs) = ev.get("displayGroups").and_then(|v| v.as_array()) else { continue };
                    for dg in dgs {
                        let Some(mkts) = dg.get("markets").and_then(|v| v.as_array()) else { continue };
                        for m in mkts {
                            if m.get("description").and_then(|v| v.as_str()) != Some("Moneyline") {
                                continue;
                            }
                            if m.pointer("/period/main").and_then(|v| v.as_bool()) != Some(true) {
                                continue;
                            }
                            let Some(outs) = m.get("outcomes").and_then(|v| v.as_array()) else { continue };
                            if outs.len() != 2 { continue; }
                            let n0 = outs[0].get("description").and_then(|v| v.as_str()).unwrap_or("");
                            let n1 = outs[1].get("description").and_then(|v| v.as_str()).unwrap_or("");
                            let d0 = outs[0].pointer("/price/decimal").and_then(|v| v.as_str()).and_then(|s| s.parse::<f64>().ok());
                            let d1 = outs[1].pointer("/price/decimal").and_then(|v| v.as_str()).and_then(|s| s.parse::<f64>().ok());
                            let (Some(d0), Some(d1)) = (d0, d1) else { continue };
                            for g in games.iter().filter(|g| g.sport == sport) {
                                if team_matches(n0, &g.team0) && team_matches(n1, &g.team1) {
                                    if let Some(p) = novig_prob(d0, d1) {
                                        updates.push((g.clone(), p));
                                    }
                                } else if team_matches(n1, &g.team0) && team_matches(n0, &g.team1) {
                                    if let Some(p) = novig_prob(d1, d0) {
                                        updates.push((g.clone(), p));
                                    }
                                }
                            }
                        }
                    }
                }
            }
            let parse_us = t_parse.elapsed().as_micros() as u64;
            for (g, p) in updates {
                record_quote(
                    &state,
                    &g,
                    "bovada",
                    Quote { ts_ms: ts, prob: p, bid: None, ask: None, bid_sz: None, ask_sz: None, rtt_ms, parse_us },
                    None,
                    0.0008,
                )
                .await;
            }
        }
    }
}

async fn run_kambi(client: Client, games: Vec<Game>, state: Arc<Mutex<SharedState>>) {
    let mut iv = tokio::time::interval(Duration::from_millis(500));
    let url = "https://eu-offering-api.kambicdn.com/offering/v2018/ub/listView/basketball/nba/all/all/matches.json?lang=en_US&market=ZZ";
    loop {
        iv.tick().await;
        let t0 = Instant::now();
        let Ok(resp) = client.get(url).send().await else { continue };
        let Ok(bytes) = resp.bytes().await else { continue };
        let rtt_ms = t0.elapsed().as_secs_f64() * 1000.0;
        let t_parse = Instant::now();
        let Ok(val) = serde_json::from_slice::<Value>(&bytes) else { continue };
        let ts = now_ms();
        let mut updates = Vec::new();
        if let Some(evs) = val.get("events").and_then(|v| v.as_array()) {
            for ev in evs {
                let Some(bos) = ev.get("betOffers").and_then(|v| v.as_array()) else { continue };
                for bo in bos {
                    let Some(outs) = bo.get("outcomes").and_then(|v| v.as_array()) else { continue };
                    if outs.len() != 2 { continue; }
                    let n0 = outs[0].get("label").and_then(|v| v.as_str()).unwrap_or("");
                    let n1 = outs[1].get("label").and_then(|v| v.as_str()).unwrap_or("");
                    let d0 = outs[0].get("odds").and_then(|v| v.as_f64()).map(|x| x / 1000.0);
                    let d1 = outs[1].get("odds").and_then(|v| v.as_f64()).map(|x| x / 1000.0);
                    let (Some(d0), Some(d1)) = (d0, d1) else { continue };
                    for g in games.iter().filter(|g| g.sport == "nba") {
                        if team_matches(n0, &g.team0) && team_matches(n1, &g.team1) {
                            if let Some(p) = novig_prob(d0, d1) {
                                updates.push((g.clone(), p));
                            }
                        } else if team_matches(n1, &g.team0) && team_matches(n0, &g.team1) {
                            if let Some(p) = novig_prob(d1, d0) {
                                updates.push((g.clone(), p));
                            }
                        }
                    }
                }
            }
        }
        let parse_us = t_parse.elapsed().as_micros() as u64;
        for (g, p) in updates {
            record_quote(
                &state,
                &g,
                "kambi",
                Quote { ts_ms: ts, prob: p, bid: None, ask: None, bid_sz: None, ask_sz: None, rtt_ms, parse_us },
                None,
                0.0008,
            )
            .await;
        }
    }
}

async fn run_kalshi(client: Client, games: Vec<Game>, state: Arc<Mutex<SharedState>>) {
    let mut ticker_map: HashMap<String, Game> = HashMap::new();
    for g in &games {
        if let Some(t) = &g.kalshi_ticker0 {
            ticker_map.insert(t.clone(), g.clone());
        }
    }
    let mut iv = tokio::time::interval(Duration::from_millis(600));
    loop {
        iv.tick().await;
        for series in ["KXNBAGAME", "KXNHLGAME"] {
            let url = format!(
                "https://api.elections.kalshi.com/trade-api/v2/markets?series_ticker={}&status=open&limit=200",
                series
            );
            let t0 = Instant::now();
            let Ok(resp) = client.get(&url).send().await else { continue };
            let Ok(bytes) = resp.bytes().await else { continue };
            let rtt_ms = t0.elapsed().as_secs_f64() * 1000.0;
            let t_parse = Instant::now();
            let Ok(val) = serde_json::from_slice::<Value>(&bytes) else { continue };
            let ts = now_ms();
            let mut updates = Vec::new();
            if let Some(ms) = val.get("markets").and_then(|v| v.as_array()) {
                for m in ms {
                    let ticker = m.get("ticker").and_then(|v| v.as_str()).unwrap_or("");
                    let Some(g) = ticker_map.get(ticker) else { continue };
                    let bid = m.get("yes_bid_dollars").and_then(|v| v.as_str()).and_then(|s| s.parse::<f64>().ok());
                    let ask = m.get("yes_ask_dollars").and_then(|v| v.as_str()).and_then(|s| s.parse::<f64>().ok());
                    if let (Some(b), Some(a)) = (bid, ask) {
                        if a > 0.0 && a <= 1.0 && b >= 0.0 {
                            updates.push((g.clone(), b, a));
                        }
                    }
                }
            }
            let parse_us = t_parse.elapsed().as_micros() as u64;
            for (g, b, a) in updates {
                record_quote(
                    &state,
                    &g,
                    "kalshi",
                    Quote {
                        ts_ms: ts,
                        prob: (b + a) / 2.0,
                        bid: Some(b),
                        ask: Some(a),
                        bid_sz: None,
                        ask_sz: None,
                        rtt_ms,
                        parse_us,
                    },
                    None,
                    0.0005,
                )
                .await;
            }
        }
    }
}

async fn run_clob_rtt(client: Client, state: Arc<Mutex<SharedState>>) {
    let mut iv = tokio::time::interval(Duration::from_secs(5));
    loop {
        iv.tick().await;
        let t0 = Instant::now();
        if client.get("https://clob.polymarket.com/time").send().await.is_ok() {
            let rtt = t0.elapsed().as_secs_f64() * 1000.0;
            state.lock().await.clob_rtts.push(rtt);
        }
    }
}

#[tokio::main]
async fn main() {
    let run_secs: u64 = std::env::var("RUN_SECS")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(600);
    let out_path = std::env::var("OUT_PATH").unwrap_or_else(|_| "events.jsonl".to_string());

    let client = Client::builder()
        .user_agent("Mozilla/5.0")
        .pool_max_idle_per_host(8)
        .tcp_nodelay(true)
        .timeout(Duration::from_secs(4))
        .build()
        .unwrap();

    let games = discover_games(&client).await;
    println!("Discovered {} matched games:", games.len());
    for g in &games {
        println!(
            "  [{}] {} ({} vs {}) | start={} | kalshi={:?}",
            g.sport, g.slug, g.team0, g.team1, g.start, g.kalshi_ticker0
        );
    }

    let log_file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(&out_path)
        .expect("open log file");

    let state = Arc::new(Mutex::new(SharedState {
        quotes: HashMap::new(),
        stats: HashMap::new(),
        pm_ws_msgs: 0,
        pm_ws_parse_us_sum: 0,
        pm_ws_lag_samples: Vec::new(),
        clob_rtts: Vec::new(),
        log_file,
    }));

    tokio::spawn(run_pm_ws(games.clone(), state.clone()));
    tokio::spawn(run_fanduel(client.clone(), games.clone(), state.clone()));
    tokio::spawn(run_bovada(client.clone(), games.clone(), state.clone()));
    tokio::spawn(run_kambi(client.clone(), games.clone(), state.clone()));
    tokio::spawn(run_kalshi(client.clone(), games.clone(), state.clone()));
    tokio::spawn(run_clob_rtt(client.clone(), state.clone()));

    let start = Instant::now();
    let mut rep = tokio::time::interval(Duration::from_secs(30));
    rep.tick().await;
    while start.elapsed().as_secs() < run_secs {
        rep.tick().await;
        let st = state.lock().await;
        println!(
            "\n=== SUMMARY @ {}s | PM_WS msgs={} avg_parse={}us ===",
            start.elapsed().as_secs(),
            st.pm_ws_msgs,
            if st.pm_ws_msgs > 0 { st.pm_ws_parse_us_sum / st.pm_ws_msgs } else { 0 }
        );
        if !st.clob_rtts.is_empty() {
            let mut r = st.clob_rtts.clone();
            r.sort_by(|a, b| a.partial_cmp(b).unwrap());
            println!(
                "  CLOB warm HTTP/2 RTT: min={:.1}ms med={:.1}ms p95={:.1}ms (n={})",
                r[0],
                r[r.len() / 2],
                r[(r.len() * 95) / 100],
                r.len()
            );
        }
        if !st.pm_ws_lag_samples.is_empty() {
            let mut l = st.pm_ws_lag_samples.clone();
            l.sort();
            println!(
                "  PM WS server->local lag: min={}ms med={}ms p95={}ms (n={})",
                l[0],
                l[l.len() / 2],
                l[(l.len() * 95) / 100],
                l.len()
            );
        }
        for (v, (cnt, rtt_sum, pus_sum, moves)) in &st.stats {
            println!(
                "  {:12}: polls/ev={:5} moves={:4} avg_rtt={:5.1}ms avg_parse={:4}us",
                v,
                cnt,
                moves,
                if *cnt > 0 { rtt_sum / (*cnt as f64) } else { 0.0 },
                if *cnt > 0 { pus_sum / cnt } else { 0 }
            );
        }
        // Snapshot table of divergences right now
        for g in &games {
            if let Some(m) = st.quotes.get(&g.slug) {
                let mut parts = Vec::new();
                for v in ["polymarket", "kalshi", "fanduel", "bovada", "kambi"] {
                    if let Some(q) = m.get(v) {
                        parts.push(format!("{}={:.1}%", &v[..2], q.prob * 100.0));
                    }
                }
                if parts.len() >= 2 {
                    println!("  {:24}: {}", g.slug, parts.join(" | "));
                }
            }
        }
    }
    println!("Done after {}s, log saved to {}", start.elapsed().as_secs(), out_path);
}
