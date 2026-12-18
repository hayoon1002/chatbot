import json
import os
import time
import urllib.parse
import urllib.error
import urllib.request
from datetime import datetime

import streamlit as st


BASE = os.path.dirname(os.path.abspath(__file__))
PROFILE_DIR = os.path.join(BASE, "profiles")
HISTORY_DIR = os.path.join(BASE, "histories")
LEGACY_PROFILE = os.path.join(BASE, "student_profile.json")
LEGACY_HISTORY = os.path.join(BASE, "counsel_history.json")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
AUTO_FREE_MODEL = "openrouter/free"
DEFAULT_MODEL = AUTO_FREE_MODEL

os.makedirs(PROFILE_DIR, exist_ok=True)
os.makedirs(HISTORY_DIR, exist_ok=True)


def read_json(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as file:
        return json.load(file)


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)


def student_path(student_id, directory):
    student_id = student_id.strip()
    if not student_id:
        raise ValueError("학번을 입력하세요.")
    return os.path.join(directory, urllib.parse.quote(student_id, safe="") + ".json")


def migrate_legacy():
    profile = read_json(LEGACY_PROFILE)
    if not isinstance(profile, dict):
        return
    student_id = str(profile.get("studentId", "")).strip()
    if not student_id:
        return
    profile_path = student_path(student_id, PROFILE_DIR)
    if not os.path.exists(profile_path):
        write_json(profile_path, profile)
    history_path = student_path(student_id, HISTORY_DIR)
    if not os.path.exists(history_path):
        history = read_json(LEGACY_HISTORY)
        write_json(history_path, history if isinstance(history, list) else [])


migrate_legacy()


def load_profile(student_id):
    profile = read_json(student_path(student_id, PROFILE_DIR))
    return profile if isinstance(profile, dict) else None


def load_history(student_id):
    history = read_json(student_path(student_id, HISTORY_DIR))
    return history if isinstance(history, list) else []


def save_profile(profile):
    student_id = str(profile.get("studentId", "")).strip()
    if not student_id:
        raise ValueError("학번을 입력하세요.")
    if not str(profile.get("name", "")).strip():
        raise ValueError("이름을 입력하세요.")
    write_json(student_path(student_id, PROFILE_DIR), profile)
    history_path = student_path(student_id, HISTORY_DIR)
    if not os.path.exists(history_path):
        write_json(history_path, [])


def append_history(student_id, question, answer):
    history_path = student_path(student_id, HISTORY_DIR)
    history = read_json(history_path)
    if not isinstance(history, list):
        history = []
    history.append({
        "time": datetime.now().astimezone().isoformat(),
        "studentId": student_id,
        "question": question,
        "answer": answer,
    })
    write_json(history_path, history)


def openrouter_key():
    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not key:
        key = os.getenv("OPEN_ROUTER_API_KEY", "").strip()
    if not key:
        try:
            key = str(st.secrets["OPENROUTER_API_KEY"]).strip()
        except Exception:
            key = ""
    return key


def openrouter_http_error(error):
    body = error.read().decode("utf-8", errors="replace").strip()
    detail = body
    try:
        payload = json.loads(body)
        api_error = payload.get("error", payload)
        if isinstance(api_error, dict):
            detail = str(api_error.get("message") or api_error.get("detail") or body)
            metadata = api_error.get("metadata")
            if isinstance(metadata, dict):
                provider = metadata.get("provider_name")
                raw = metadata.get("raw")
                metadata_details = []
                if provider:
                    metadata_details.append("provider=" + str(provider))
                if raw:
                    metadata_details.append("raw=" + str(raw))
                if metadata_details:
                    detail += " (" + "; ".join(metadata_details) + ")"
        elif api_error:
            detail = str(api_error)
    except (json.JSONDecodeError, AttributeError):
        pass

    if error.code == 429:
        return (
            "OpenRouter 또는 업스트림 공급자의 요청 제한을 받았습니다(HTTP 429). "
            "무료 모델은 공급자별 용량 제한이나 일시적 과부하가 흔합니다. "
            "잠시 후 다시 시도하거나 다른 모델로 전환하고, 계정 크레딧과 사용 제한을 확인하세요."
            + ((" 서버 응답: " + detail) if detail else "")
        )
    if error.code in (500, 502, 503, 504):
        return "OpenRouter 서버가 일시적으로 응답하지 않습니다(HTTP {0}). 잠시 후 다시 시도하세요.".format(error.code)
    return "OpenRouter 요청 실패(HTTP {0})".format(error.code) + ((": " + detail) if detail else "")


def stream_openrouter(api_key, model, messages):
    payload = json.dumps({
        "model": model,
        "messages": messages,
        "stream": True,
    }).encode("utf-8")
    request = urllib.request.Request(
        OPENROUTER_URL,
        data=payload,
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "HTTP-Referer": os.getenv("OPENROUTER_SITE_URL", "http://localhost"),
            "X-Title": os.getenv("OPENROUTER_APP_NAME", "Student Counsel Chatbot"),
        },
        method="POST",
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                for raw_line in response:
                    line = raw_line.decode("utf-8").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if "error" in chunk:
                        api_error = chunk["error"]
                        message = api_error.get("message", str(api_error)) if isinstance(api_error, dict) else str(api_error)
                        raise RuntimeError(message)
                    choices = chunk.get("choices", [])
                    if not choices:
                        continue
                    delta = choices[0].get("delta", {})
                    text = delta.get("content")
                    if text:
                        yield text
                return
        except urllib.error.HTTPError as error:
            message = openrouter_http_error(error)
            if error.code in (429, 500, 502, 503, 504) and attempt < 2:
                retry_after = error.headers.get("Retry-After")
                try:
                    delay = max(1, int(retry_after)) if retry_after else 1 * (2 ** attempt)
                except (TypeError, ValueError):
                    delay = 1 * (2 ** attempt)
                time.sleep(delay)
                continue
            raise RuntimeError(message)


st.set_page_config(page_title="학생 상담 챗봇", layout="wide")
st.title("학생 상담 챗봇")

api_key = openrouter_key()
st.sidebar.header("OpenRouter API 설정")
if not api_key:
    with st.sidebar.container(border=True):
        st.caption("키가 설정되지 않았습니다. 아래에 입력하거나 Streamlit Secrets에 등록하세요.")
        entered_key = st.text_input(
            "OpenRouter API 키",
            type="password",
            key="openrouter_api_key_input",
            placeholder="sk-or-v1-...",
            help="키는 화면에 가려져 표시되며 코드나 GitHub에 저장되지 않습니다.",
        )
        api_key = entered_key.strip()
else:
    st.sidebar.success("OpenRouter API 키가 안전하게 설정되어 있습니다.")

model = os.getenv("OPENROUTER_MODEL", "").strip() or DEFAULT_MODEL
st.sidebar.caption("모델: " + model)
if model == AUTO_FREE_MODEL:
    st.sidebar.caption("무료 모델을 OpenRouter가 자동 선택합니다.")

left, right = st.columns([1, 2], gap="large")

with left:
    st.subheader("학생 프로필")
    student_id = st.text_input("학번", key="student_id")
    if st.button("조회", use_container_width=True):
        sid = student_id.strip()
        if not sid:
            st.warning("학번을 입력하세요.")
        else:
            profile = load_profile(sid)
            history = load_history(sid)
            st.session_state.loaded_profile = profile
            st.session_state.loaded_history = history
            st.session_state.loaded_student_id = sid
            st.session_state.lookup_done = True
            profile = profile if isinstance(profile, dict) else {}
            st.session_state.profile_name = str(profile.get("name", "") or "")
            st.session_state.profile_major = str(profile.get("major", "") or "")
            st.session_state.profile_strength = str(profile.get("strength", "") or "")
            st.session_state.profile_activities = str(profile.get("activities", "") or "")
            st.session_state.profile_concern = str(profile.get("concern", "") or "")
            if profile:
                if history:
                    st.success(f"기존 상담 이력 {len(history)}건이 있습니다.")
                else:
                    st.info("기존 프로필은 있지만 상담 이력이 없습니다.")
            elif history:
                st.warning("이력은 있지만 프로필이 없습니다.")
            else:
                st.info("기존 데이터가 없습니다. 새 프로필을 입력하세요.")

    profile = st.session_state.get("loaded_profile")
    loaded_sid = st.session_state.get("loaded_student_id")
    same_student = loaded_sid == student_id.strip()
    profile = profile if same_student and isinstance(profile, dict) else {}

    name = st.text_input("이름", value=profile.get("name", ""), key="profile_name")
    major = st.text_input("희망 학과", value=profile.get("major", ""), key="profile_major")
    strength = st.text_input("강점 과목", value=profile.get("strength", ""), key="profile_strength")
    activities = st.text_area(
        "세특/동아리 키워드",
        value=profile.get("activities", ""),
        height=100,
        key="profile_activities",
    )
    concern = st.text_area(
        "현재 고민",
        value=profile.get("concern", ""),
        height=100,
        key="profile_concern",
    )

    if st.button("프로필 파일 저장", use_container_width=True):
        try:
            save_profile({
                "name": name,
                "studentId": student_id.strip(),
                "major": major,
                "strength": strength,
                "activities": activities,
                "concern": concern,
            })
            st.success("개인 프로필을 저장했습니다.")
            st.session_state.loaded_profile = load_profile(student_id.strip())
            st.session_state.loaded_student_id = student_id.strip()
        except ValueError as error:
            st.error(str(error))

with right:
    st.subheader("AI 상담")
    active_sid = st.session_state.get("loaded_student_id")
    if active_sid and active_sid == student_id.strip():
        history = st.session_state.get("loaded_history", [])
        for item in history:
            with st.chat_message("user"):
                st.write(item.get("question", ""))
            with st.chat_message("assistant"):
                st.write(item.get("answer", ""))

    prompt = st.chat_input("궁금한 점을 입력하세요")
    if prompt:
        sid = student_id.strip()
        if not sid:
            st.error("학번을 입력하고 조회하세요.")
        elif not load_profile(sid):
            st.error("먼저 프로필을 조회하거나 저장하세요.")
        elif not api_key:
            st.error("OpenRouter API 키가 필요합니다.")
        else:
            profile = load_profile(sid)
            history = load_history(sid)
            previous = "\n".join(
                "[{0}] 질문: {1}\n답변: {2}".format(
                    item.get("time", ""), item.get("question", ""), item.get("answer", "")
                )
                for item in history if isinstance(item, dict)
            )
            system_prompt = (
                "다음은 학생 상담 대상의 프로필입니다.\n"
                + json.dumps(profile, ensure_ascii=False)
                + "\n\n이전 상담 기록:\n"
                + (previous or "없음")
                + "\n\n이전 상담 기록을 참고하여 한국어로 답하세요."
            )
            with st.chat_message("user"):
                st.write(prompt)
            with st.chat_message("assistant"):
                placeholder = st.empty()
                answer = ""
                try:
                    for text in stream_openrouter(
                        api_key,
                        model,
                        [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": prompt},
                        ],
                    ):
                        answer += text
                        placeholder.markdown(answer)
                    if not answer:
                        placeholder.warning("모델 응답이 없습니다.")
                    else:
                        append_history(sid, prompt, answer)
                        st.session_state.loaded_history = load_history(sid)
                except Exception as error:
                    placeholder.error("OpenRouter 요청 실패: " + str(error))

    if st.button("상담 기록 저장 / 화면 초기화"):
        st.session_state.loaded_history = []
        st.session_state.loaded_profile = None
        st.rerun()
