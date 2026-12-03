"use strict";

// 서버에서 온 글자(파일 이름, 로그 메시지, 조종자 이름)는 올린 사람이 정한 값이다.
// 화면에는 언제나 textContent 로만 넣는다. innerHTML 을 쓰지 않는다.

const $ = (id) => document.getElementById(id);
const PAGE_SIZE = 20;
const NONE = "없음";
let page = 1;
let filters = {};

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function shown(value) {
  return value === null || value === undefined || value === "" ? NONE : String(value);
}

function withUnit(value, unit, digits = 1) {
  return typeof value === "number" ? `${value.toFixed(digits)} ${unit}` : NONE;
}

function duration(value) {
  if (typeof value !== "number") return NONE;
  const total = Math.round(value);
  return total >= 60 ? `${Math.floor(total / 60)}분 ${total % 60}초` : `${value.toFixed(1)}초`;
}

function localTime(iso) {
  if (!iso) return NONE;
  return new Date(iso).toLocaleString("ko-KR", { dateStyle: "medium", timeStyle: "short" });
}

function megabytes(bytes) {
  return `${(bytes / 1e6).toFixed(2)} MB`;
}

function state(log) {
  if (log.summary_status === "timeout") return { label: "요약 시간 초과", kind: "bad" };
  if (log.summary_status !== "ok") return { label: "요약 실패", kind: "bad" };
  if (log.truncated) return { label: "중간에 끊김", kind: "warn" };
  return { label: "정상", kind: "good" };
}

function notice(message) {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}

async function api(path) {
  const response = await fetch(path, { headers: { Accept: "application/json" } });
  if (response.status === 401) {
    // 화면을 다시 부르면 서버가 그룹웨어 로그인 화면으로 보낸다.
    location.reload();
    throw new Error("로그인이 필요하다");
  }
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.detail || `서버 오류 (HTTP ${response.status})`);
  }
  return response.json();
}

async function loadMe() {
  const me = await api("api/me");
  if (me.name) {
    $("who").textContent = `${me.name} 님`;
    if (!$("pilot").value) $("pilot").value = me.name;
  } else if (me.auth === "none") {
    $("who").textContent = "로그인 확인 없이 실행 중";
  }
}

async function loadList() {
  const query = new URLSearchParams({ page: String(page), page_size: String(PAGE_SIZE) });
  for (const [name, value] of Object.entries(filters)) {
    if (value) query.set(name, value);
  }
  const result = await api(`api/logs?${query}`);
  const rows = $("rows");
  rows.replaceChildren();
  for (const log of result.items) {
    const summary = log.summary;
    const row = element("tr");
    row.tabIndex = 0;
    row.append(
      element("td", localTime(log.uploaded_at)),
      element("td", shown(log.original_filename)),
      element("td", shown(summary.hardware)),
      element("td", shown(summary.firmware_version)),
      element("td", duration(summary.log_duration_s)),
      element("td", withUnit(summary.max_altitude_m, "m")),
      element("td", withUnit(summary.min_battery_voltage_v, "V", 2)),
      element("td", shown(log.pilot)),
    );
    const { label, kind } = state(log);
    const cell = element("td");
    cell.append(element("span", label, `badge ${kind}`));
    row.append(cell);
    row.addEventListener("click", () => openDetail(log.log_id));
    row.addEventListener("keydown", (event) => {
      if (event.key === "Enter") openDetail(log.log_id);
    });
    rows.append(row);
  }
  const pages = Math.max(1, Math.ceil(result.total / PAGE_SIZE));
  $("total").textContent = `${result.total}건`;
  $("empty").hidden = result.total !== 0;
  $("page-label").textContent = `${page} / ${pages}`;
  $("prev").disabled = page <= 1;
  $("next").disabled = page >= pages;
}

async function openDetail(logId) {
  const log = await api(`api/logs/${encodeURIComponent(logId)}`);
  const summary = log.summary;
  $("detail-title").textContent = shown(log.original_filename);

  const { label, kind } = state(log);
  const warning = $("detail-warning");
  warning.hidden = kind === "good";
  warning.textContent =
    kind === "bad"
      ? "요약을 끝까지 뽑지 못한 기록입니다. 원본은 보관되어 있고, 같은 파일을 다시 올리면 요약을 다시 뽑습니다."
      : "중간에 끊긴 기록입니다. 끊긴 곳까지의 내용으로 요약했습니다.";

  const fields = [
    ["상태", label],
    ["올린 시각", localTime(log.uploaded_at)],
    ["올린 사람", shown(log.uploaded_by)],
    ["파일 크기", megabytes(log.size_bytes)],
    ["기체 UUID", shown(log.vehicle_uuid)],
    ["하드웨어", shown(summary.hardware)],
    ["펌웨어", shown(summary.firmware_version)],
    ["기록 시작 시각", localTime(summary.start_time_utc)],
    ["기록 길이", duration(summary.log_duration_s)],
    ["비행 시간", duration(summary.flight_time_s)],
    ["최대 고도", withUnit(summary.max_altitude_m, "m")],
    ["최대 속도", withUnit(summary.max_speed_m_s, "m/s")],
    ["배터리 최저 전압", withUnit(summary.min_battery_voltage_v, "V", 2)],
    ["드롭아웃", `${shown(summary.dropout_count)}회, ${withUnit(summary.dropout_duration_s, "초", 2)}`],
    ["조종자", shown(log.pilot)],
    ["프로젝트", shown(log.project)],
    ["비행 목적", shown(log.purpose)],
    ["메모", shown(log.note)],
  ];
  const list = $("detail-fields");
  list.replaceChildren();
  for (const [name, value] of fields) {
    const pair = element("div");
    pair.append(element("dt", name), element("dd", value));
    list.append(pair);
  }

  const modes = $("detail-modes");
  modes.replaceChildren();
  const entries = Object.entries(summary.flight_modes || {});
  if (entries.length === 0) modes.append(element("li", NONE));
  for (const [name, secondsInMode] of entries) {
    modes.append(element("li", `${name}: ${duration(secondsInMode)}`));
  }

  const messages = $("detail-messages");
  messages.replaceChildren();
  const items = summary.messages || [];
  $("detail-message-count").textContent = `${shown(summary.message_count)}건`;
  if (items.length === 0) {
    const row = element("tr");
    const cell = element("td", NONE);
    cell.colSpan = 3;
    row.append(cell);
    messages.append(row);
  }
  for (const message of items) {
    const row = element("tr");
    row.append(element("td", duration(message.time_s)), element("td", shown(message.level)), element("td", shown(message.text)));
    messages.append(row);
  }

  $("detail-download").href = `api/logs/${encodeURIComponent(log.log_id)}/file`;
  $("detail").showModal();
}

function upload(form) {
  const status = $("upload-status");
  const progress = $("progress");
  const button = $("upload-button");
  const request = new XMLHttpRequest();
  request.open("POST", "api/logs");
  request.responseType = "json";
  request.upload.addEventListener("progress", (event) => {
    if (event.lengthComputable) progress.value = (event.loaded / event.total) * 100;
    status.textContent = event.loaded === event.total ? "요약을 뽑는 중입니다" : "올리는 중입니다";
  });
  const finish = (message) => {
    status.textContent = message;
    progress.hidden = true;
    button.disabled = false;
  };
  request.addEventListener("load", () => {
    const body = request.response || {};
    if (request.status === 401) {
      location.reload();
    } else if (request.status === 201) {
      finish("저장했습니다.");
    } else if (request.status === 200) {
      finish("이미 올라와 있는 기록입니다. 새로 저장하지 않았습니다.");
    } else {
      finish(`올리지 못했습니다: ${body.detail || `HTTP ${request.status}`}`);
      return;
    }
    $("file").value = "";
    page = 1;
    loadList().catch(report);
  });
  request.addEventListener("error", () => finish("올리지 못했습니다: 서버에 연결할 수 없습니다."));
  progress.value = 0;
  progress.hidden = false;
  button.disabled = true;
  status.textContent = "올리는 중입니다";
  request.send(new FormData(form));
}

function report(error) {
  notice(`불러오지 못했습니다: ${error.message}`);
}

$("upload-form").addEventListener("submit", (event) => {
  event.preventDefault();
  upload(event.target);
});

$("filter-form").addEventListener("submit", (event) => {
  event.preventDefault();
  filters = Object.fromEntries(new FormData(event.target));
  page = 1;
  loadList().catch(report);
});

$("filter-form").addEventListener("reset", () => {
  filters = {};
  page = 1;
  loadList().catch(report);
});

$("prev").addEventListener("click", () => {
  page -= 1;
  loadList().catch(report);
});

$("next").addEventListener("click", () => {
  page += 1;
  loadList().catch(report);
});

$("detail-close").addEventListener("click", () => $("detail").close());

loadMe().catch(report);
loadList().catch(report);
