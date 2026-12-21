import calendar
import hashlib
import html as html_lib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from io import StringIO
from urllib.parse import quote

import pandas as pd
import requests
import streamlit as st
import streamlit.components.v1 as components
import urllib3
from bs4 import BeautifulSoup

# SSL 보안 경고 무시 (일부 도매 사이트 크롤링 오류 방지)
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

st.set_page_config(page_title="스마트스토어 위탁판매 올인원 ERP", layout="wide", initial_sidebar_state="expanded")

# 한국 시간(KST) 기준 오늘 날짜 및 현재 시각 계산
KST = timezone(timedelta(hours=9))
now_kst = datetime.now(KST)
today = now_kst.date()

# copy_assistant.py 연동 (파일 누락 시 최소 안전 폴백 제공)
try:
    from copy_assistant import (
        _extract_facts,
        _get_secret,
        _pick_fallback_models,
        _sanitize_memo_for_prompt,
        detect_bundle_mode,
        detect_category,
        fetch_available_gemini_models,
        render_ai_copy_bar,
        render_edit_fields,
    )
    HAS_COPY_ASSISTANT = True
except Exception:
    HAS_COPY_ASSISTANT = False

    def detect_bundle_mode(p_name, memo_str=""):
        t_name = str(p_name or "")
        combined = f"{t_name} {memo_str or ''}"
        if any(k in combined for k in ["조합세트", "조합 세트", "조합", "모음세트", "모음전", "혼합세트"]):
            return "combo"
        if re.search(r"[가-힣A-Za-z]{2,}\s*\+\s*[가-힣A-Za-z]{2,}", t_name):
            return "combo"
        if re.search(r"(?:^|\s|\)|\[)1\s*\+\s*1(?:\s|\)|\]|$)|2\s*세트|[×xX*]\s*2(?:\D|$)|2\s*묶음", combined):
            return "double"
        return "single"

    def detect_category(p_name, memo_str=""):
        t = f"{p_name} {memo_str}".lower()
        has_oil = any(k in t for k in ["오일", "올리브", "아보카도", "아보오일", "참기름", "들기름", "식용유"])
        has_can = any(k in t for k in ["런천미트", "통조림", "햄", "스팸", "참치", "라면", "만두", "즉석", "간편식"])
        if has_oil and has_can:
            return "가공식품 · 오일/통조림 조합세트"
        if has_oil:
            return "일반식품 · 오일류"
        if has_can:
            return "가공식품 · 통조림/간편식"
        if any(k in t for k in ["식품", "과일", "홍삼", "커피", "차", "음료", "과자", "소스", "김", "쌀"]):
            return "일반식품 · 음료/간식/선물세트"
        if any(k in t for k in ["캠핑", "피크닉", "테이블", "의자", "화로", "랜턴", "텐트", "매트", "차박"]):
            return "캠핑·피크닉·레저"
        if any(k in t for k in ["충전", "배터리", "손난로", "가습기", "청소기", "선풍기", "무선", "led", "차량", "거치대"]):
            return "소형가전·디지털·차량용"
        if any(k in t for k in ["수납", "정리", "트리", "크리스마스", "무드등", "파우치", "가방", "우산", "양산", "방석"]):
            return "생활·수납·인테리어·시즌소품"
        return "일반 잡화/라이프스타일"

    def _extract_facts(p_name, memo_str, ship_cost=0):
        combined = f"{p_name} {memo_str}"
        origin = "국내산" if "국내산" in combined else ""
        m_cut = re.search(r"(\d{1,2})\s*시\s*(?:당일배송|당일발송|이전)", combined)
        cutoff = f"평일 {m_cut.group(1)}시 이전 주문 시 당일출고(도매처 기준)" if m_cut else ""
        m_shelf = re.search(r"(?:유통기한|소비기한)\s*([0-9]+\s*(?:년|개월|일))", combined)
        shelf_life = f"표기 기준 {m_shelf.group(1)} (입고별 상이, 상세 확인)" if m_shelf else ""
        m_vol = re.search(
            r"(\d+(?:\.\d+)?\s*(?:g|kg|ml|mL|L|포|캔|병|팩|개)\s*[×xX*]\s*\d+\s*(?:개|캔|병|포|팩|세트|입)?)",
            combined,
        )
        volume = m_vol.group(1).strip() if m_vol else ""
        min_price = 0
        m_mult = re.search(r"판매준수가[^0-9]*[0-9,]+\s*[×xX*]\s*\d+\s*=\s*([0-9,]+)", str(memo_str or ""))
        if m_mult:
            min_price = int(m_mult.group(1).replace(",", ""))
        else:
            m_single = re.search(r"(?:판매준수가|준수가)\s*[:：]?\s*([0-9,]+)\s*원", str(memo_str or ""))
            if m_single:
                min_price = int(m_single.group(1).replace(",", ""))
        return {
            "origin": origin,
            "cutoff": cutoff,
            "shelf_life": shelf_life,
            "volume": volume,
            "min_price": min_price,
            "bundle_unverified": "합배송 미확인" in str(memo_str or ""),
            "manual_stock_check": any(k in str(memo_str or "") for k in ["수동 재고 확인", "도매의신", "로그인"]),
            "tax_type": "과세" if "과세" in combined else ("면세" if "면세" in combined else ""),
            "ship_cost": int(ship_cost or 0),
        }

    def _get_secret(key_name, default=""):
        try:
            return str(st.secrets.get(key_name, default)).strip()
        except Exception:
            return default

    def _pick_fallback_models(selected_model, model_list, dead_models, prefer_lite=True, max_tries=5):
        return [m for m in (model_list or []) if m not in dead_models][:max_tries]

    def _sanitize_memo_for_prompt(memo_str):
        return str(memo_str or "")[:400]

    def fetch_available_gemini_models(api_key, prefer_lite=True):
        return [], "copy_assistant.py 파일을 찾을 수 없습니다."


# ==========================================
# 1. 핵심 데이터베이스 (시즌 기념일 / 지재권·식품 금지어 / 블로그 금칙어 / KC인증 / 클레임방어 / 도서산간)
# ==========================================
SEASONAL_EVENTS = [
    {"month": 1, "day": 1, "name": "신정 / 새해 다짐 시즌", "items": "다이어리, 플래너, 홈트레이닝 용품, 독서대, 영양제 케이스", "keywords": "새해선물, 갓생템, 다이어리꾸미기, 홈트기구"},
    {"month": 1, "day": 25, "name": "설날 명절 선물 대목", "items": "건강기능식품, 과일/한우 선물세트 포장재, 용돈봉투, 효도 안마기, 차량용 거치대", "keywords": "설날선물세트, 부모님명절선물, 센스있는용돈봉투"},
    {"month": 2, "day": 14, "name": "발렌타인데이 / 졸업·입학식", "items": "초콜릿 DIY 키트, 남성 지갑/벨트, 꽃다발 비누꽃, 입학 백팩, 학용품 세트", "keywords": "발렌타인데이선물, 남자친구선물, 졸업식꽃다발, 신학기책가방"},
    {"month": 3, "day": 2, "name": "신학기 개학 / 봄맞이 대청소", "items": "어린이 네임스티커, 수저통, 자취방 수납함, 침구 정리함, 먼지떨이/청소용품", "keywords": "어린이집준비물, 자취방수납, 봄맞이인테리어"},
    {"month": 3, "day": 14, "name": "화이트데이", "items": "사탕/디저트 선물상자, 쥬얼리 보관함, 여성 파우치, 무드등, 향수 공병", "keywords": "화이트데이선물, 여자친구선물추천, 감성무드등"},
    {"month": 4, "day": 5, "name": "본격 봄 캠핑 & 나들이·피크닉 오픈", "items": "피크닉 매트, 감성 우드 롤테이블, 캠핑 의자, 보냉백, 차량용 피크닉 용품", "keywords": "감성캠핑용품, 한강피크닉세트, 방수피크닉매트"},
    {"month": 5, "day": 5, "name": "어린이날 (가정의 달 빅시즌)", "items": "완구/장난감, 보드게임, 어린이 킥보드, 역할놀이 세트, 아동용 카메라", "keywords": "어린이날선물추천, 조카선물, 유아장난감"},
    {"month": 5, "day": 8, "name": "어버이날 / 스승의날 (가정의 달 최고 대목)", "items": "카네이션 비누꽃/용돈박스, 손목/어깨 마사지기, 건강차 세트, 감사패/토퍼", "keywords": "어버이날용돈박스, 부모님선물추천, 스승의날선물"},
    {"month": 5, "day": 21, "name": "부부의날 / 성년의날", "items": "커플 잠옷, 커플 머그컵, 장미꽃 인테리어 소품, 미니 향수, 와인잔 세트", "keywords": "부부의날선물, 성년의날선물, 커플아이템"},
    {"month": 6, "day": 15, "name": "초여름 & 장마철 사전 대비", "items": "초경량 양산/우산, 제습제, 레인부츠, 신발 건조기, 손선풍기, 쿨매트", "keywords": "장마철필수템, 자외선차단양산, 휴대용선풍기, 냉감패드"},
    {"month": 7, "day": 20, "name": "여름 휴가철 / 물놀이·바캉스 피크", "items": "방수팩, 구명조끼, 대형 튜브, 아쿠아슈즈, 비치타월, 캐리어 파우치, 모기퇴치기", "keywords": "물놀이용품, 해외여행준비물, 캐리어정리파우치"},
    {"month": 9, "day": 15, "name": "가을 캠핑 오픈 & 추석 명절 대목", "items": "명절 선물세트, 용돈박스, 한복 소품, 캠핑 화로대, 캠핑 랜턴, 침낭", "keywords": "추석선물추천, 가을캠핑용품, 감성랜턴, 불멍화로대"},
    {"month": 10, "day": 31, "name": "할로윈 데이 & 가을 단풍 나들이", "items": "어린이 코스튬 의상, 파티 풍선/가랜드, 호박 바구니, 등산 스틱, 보온병", "keywords": "할로윈코스튬, 어린이집할로윈, 홈파티용품, 등산용품"},
    {"month": 11, "day": 11, "name": "빼빼로데이 / 수능 응원 선물", "items": "빼빼로 포장 키트, 합격 엿/초콜릿 상자, 수험생 방석, 보온 도시락, 무릎담요", "keywords": "빼빼로데이포장, 수능응원선물, 수험생필수템"},
    {"month": 11, "day": 25, "name": "첫눈 & 겨울 한파 월동준비 시작", "items": "충전식 손난로, 발난로, 온수매트, 방풍 비닐, 가습기, 차량용 성에제거기", "keywords": "겨울필수템, 사무실발난로, 휴대용손난로, 대용량가습기"},
    {"month": 12, "day": 25, "name": "크리스마스 & 연말 홈파티 대목", "items": "크리스마스 미니 트리, LED 전구, 오너먼트, 산타 양말, 와인 오프너, 파티 테이블보", "keywords": "크리스마스트리세트, 연말홈파티소품, 크리스마스선물"},
]

LEGAL_RISK_DICT = {
    "다이소": ("상표권 침해 위험", "다용도 / 가성비 생활용품"),
    "벨크로": ("상표권 등록어 (Velcro)", "찍찍이 / 접착식 테이프"),
    "뽁뽁이": ("상표권 분쟁 주의", "에어캡 / 단열시트"),
    "스팸": ("상표권 침해 위험", "통조림 햄"),
    "포스트잇": ("3M 상표권 등록어", "점착 메모지"),
    "지퍼백": ("상표권 주의", "지퍼형 비닐팩 / 밀폐백"),
    "마약": ("식약처/청소년유해 금지어", "꿀잠 / 극세사 / 푹신한"),
    "치료": ("의료기기법 위반 (공산품 사용금지)", "케어 / 도움 / 완화 보조"),
    "완치": ("의료법/허위과대광고 위반", "집중 관리 / 컨디션 케어"),
    "교정": ("의료기기 오인 주의", "바른 자세 유도 / 서포트"),
    "혈액순환": ("의료기기법 위반 주의", "온열 마사지 / 피로 케어"),
    "아토피": ("의약품 오인 위반", "민감성 피부 / 저자극 보습"),
    "통증완화": ("의료기기법 위반 주의", "시원한 안마감 / 릴렉싱"),
    "거북목": ("의료적 질환명 사용 주의", "목 받침 / 바른 자세 스트레칭"),
    "최고": ("표시광고법 절대적 표현 주의", "프리미엄 / 베스트"),
    "최초": ("표시광고법 입증 필요 단어", "신개념 / 업그레이드형"),
    # [식품표시광고법 금지어 - 일반식품/가공식품 주의]
    "혈관": ("식품표시광고법 위반 위험 (일반식품 기능성 표현)", "고소한 풍미 / 일상 식단"),
    "콜레스테롤": ("식품표시광고법 위반 위험 (건강기능식품 오인)", "깔끔한 식재료 / 가벼운 식사"),
    "다이어트": ("식품표시광고법/과대광고 주의 (일반식품)", "가벼운 한 끼 / 식단 관리용"),
    "면역력": ("식품표시광고법 위반 위험 (건강기능식품 오인)", "든든한 구성 / 선물용"),
    "항산화": ("식품표시광고법 위반 위험 (기능성 표현)", "신선한 압착 오일 / 깊은 풍미"),
    "노화방지": ("식품표시광고법 위반 위험 (질병예방·치료 오인)", "프리미엄 오일 / 홈쿡 필수템"),
    "혈당": ("식품표시광고법 위반 위험 (건강기능식품 오인)", "간편한 스틱형 / 요리 활용"),
    "피로회복": ("식품표시광고법 위반 위험 (의약품 오인)", "간편 섭취 / 활기찬 하루"),
}

BLOG_SPAM_WORDS = [
    "최저가보장", "무조건환불", "100%치료", "당일입금", "무료나눔이벤트",
    "원고료지원", "소정의수수료", "클릭시이동", "구매좌표", "총알배송보장",
    "부작용없는", "기적의효과", "만병통치", "즉시할인쿠폰지급",
]

KC_CERT_RULES = [
    {
        "category": "⚡ 전기·전자·배터리·무선 제품 (손난로, 청소기, 가습기, 랜턴, 충전기 등)",
        "keywords": ["충전", "배터리", "무선", "블루투스", "전구", "led", "가습기", "손난로", "청소기", "마사지기", "히터", "선풍기", "케이블"],
        "cert_name": "KC 전기용품 안전인증/안전확인 + 방송통신기자재(전파인증)",
        "check_point": "1) 내장 배터리(리튬이온)가 있으면 'KC 안전확인 번호' 필수!\n2) USB/블루투스/모터가 들어가면 '국립전파연구원 적합등록(R-R-...)' 번호 필수!\n3) 제품안전정보센터(safetykorea.kr)에서 도매처 인증번호가 폐기되지 않았는지 조회 필수.",
        "risk_level": "🔴 최고 위험 (미인증 판매 시 형사고발 및 스토어 즉시 정지)",
    },
    {
        "category": "👶 유아·어린이·완구·학용품 (13세 이하 사용 가능 제품)",
        "keywords": ["어린이", "유아", "아기", "키즈", "장난감", "완구", "인형", "학용품", "크레파스", "킥보드", "보행기", "네임스티커"],
        "cert_name": "KC 어린이제품 특별법 안전인증 / 안전확인 / 공급자적합성확인",
        "check_point": "1) '14세 이상 사용 가능'이라고 대충 적어놓고 어린이용 키워드를 쓰면 적발됩니다!\n2) 반드시 어린이제품 KC인증 번호와 사용연령 표기를 상세페이지에 기입하세요.",
        "risk_level": "🔴 최고 위험 (구매대행/위탁 모두 단속 1순위)",
    },
    {
        "category": "🍽️ 주방·식기·텀블러·조리도구 (입이나 음식에 닿는 모든 용품)",
        "keywords": ["텀블러", "식기", "도시락", "수저", "도마", "냄비", "프라이팬", "머그컵", "보온병", "와인잔", "실리콘조리", "거름망"],
        "cert_name": "식약처 식품용 기구 및 용기·포장 수입신고필증 (한글표시사항)",
        "check_point": "1) 해외직구/중국산 도매 상품을 식약처 정밀검역(식품용 기구 표시) 없이 팔면 식품위생법 위반입니다!\n2) 도매처에 '식약처 정식 수입신고 완료 제품'인지 꼭 확인하세요.",
        "risk_level": "🔴 최고 위험 (식약처 사이버조사단 상시 모니터링 대상)",
    },
    {
        "category": "🧪 방향제·탈취제·세정제·초·습기제거제 (생활화학제품)",
        "keywords": ["방향제", "디퓨저", "캔들", "탈취제", "세정제", "제습제", "물티슈", "모기퇴치", "기피제", "얼룩제거", "코팅제"],
        "cert_name": "환경부 안전확인대상생활화학제품 신고번호 (초록누리 조회)",
        "check_point": "1) 환경부 '초록누리(ecolife.me.go.kr)'에서 신고번호(예: 제HB21-...)를 반드시 스마트스토어 속성창에 입력해야 등록됩니다.",
        "risk_level": "🟠 주의 위험 (신고번호 누락 시 AI 모니터링 자동 판매중지)",
    },
    {
        "category": "⛺ 일반 캠핑가구·수납함·인테리어 소품·성인 잡화",
        "keywords": ["테이블", "의자", "파우치", "수납함", "가방", "지갑", "방석", "매트", "정리함", "우산", "양산"],
        "cert_name": "별도 KC 안전인증 비대상 (단, 품질경영촉진법상 한글표시사항 준수)",
        "check_point": "1) 전기/배터리가 없고 성인용인 일반 가구·잡화는 비교적 안전하게 소싱 가능합니다.\n2) 단, '피부 접촉 섬유류(잠옷, 양말, 담요)'는 가정용 섬유제품 KC(공급자적합성) 표기 여부를 확인하세요.",
        "risk_level": "🟢 안전 소싱군 (초보 위탁판매자 강력 추천 카테고리)",
    },
]

CLAIM_DEFENSE_DB = {
    "🥫 식품·오일·통조림·선물세트류": {
        "title": "식품·오일·통조림 특성 및 반품·교환 안내",
        "r1": "식품 특성상 단순 변심, 개인의 기호 차이(맛·향 등) 및 개봉·섭취·포장 훼손 후에는 전자상거래법상 교환·반품이 제한됩니다.",
        "r2": "유통·배송 중 선물용 외박스·종이 가방에 경미한 구김이 생길 수 있으며 본품 이상이 없는 경우 불량 사유에 해당하지 않습니다. 캔 뚜껑·유리병 개봉 시 상처·파손에 주의하세요.",
        "r3": "파손·오배송·변질 의심 시 폐기하지 마시고 [택배 송장 + 외박스 + 제품 사진]을 네이버 톡톡으로 보내주시면 확인 후 교환·환불 절차를 안내해 드립니다.",
    },
    "⛺ 우드·캠핑·인테리어 가구류": {
        "title": "원목 및 캠핑·조립 가구 특성 안내 (불량 비해당 사유)",
        "r1": "천연 원목 소재 특성상 나무의 결, 옹이 자국, 미세한 색상 차이 및 메꿈 자국은 자연스러운 현상으로 불량이 아닙니다.",
        "r2": "금속/알루미늄 프레임 제조 및 유통 과정 특성상 사용에 지장이 없는 미세한 생활 스크래치나 도장 뭉침이 있을 수 있습니다.",
        "r3": "야외에서 1회라도 사용하셨거나 조립 흔적(나사 체결 자국)이 남은 경우 단순변심 반품 및 무상 교환이 불가합니다.",
    },
    "⚡ 소형가전·충전식·전자기기류": {
        "title": "충전식 전자기기 사용 및 교환·반품 필독 안내",
        "r1": "수령 직후에는 배터리 잔량이 부족할 수 있으니 반드시 동봉된 케이블과 정격 어댑터(5V 1~2A 권장, 고속충전기 지양)로 완충 후 작동해 주세요.",
        "r2": "개봉 후 정품 박스 훼손, 보호 필름 제거, 사용 흔적이 있는 경우 전자상거래법에 의거 단순변심 반품이 제한됩니다.",
        "r3": "초기 불량 의심 시 폐기하지 마시고 [작동 영상 또는 사진]을 네이버 톡톡으로 보내주시면 확인 즉시 무상 교환 절차를 안내해 드립니다.",
    },
    "👗 의류·패브릭·침구·잡화류": {
        "title": "패브릭·의류·잡화 사이즈 및 세탁 주의사항 안내",
        "r1": "측정 방법과 위치에 따라 1~3cm 내외의 사이즈 오차가 발생할 수 있으며, 모니터/스마트폰 해상도에 따라 실제 색상과 차이가 있을 수 있습니다.",
        "r2": "대량 생산 공정상 실밥 마감, 초크 자국, 포장 시 발생한 구김은 불량 사유에 해당하지 않습니다.",
        "r3": "상품 택(Tag) 제거, 세탁 후, 향수·화장품·오염이 묻은 경우에는 어떠한 사유로도 교환 및 환불이 어렵습니다.",
    },
    "🍽️ 주방·식기·생활리빙 용품": {
        "title": "도자기·유리·스테인리스 주방용품 공정 특성 안내",
        "r1": "도자기/유리 제조 공정상 발생하는 미세한 기포, 돌기, 유약 흐름 자국, 검은 점(철분)은 정상 범주이며 불량이 아닙니다.",
        "r2": "스테인리스 제품은 첫 사용 전 식용유와 베이킹소다(연마제 제거 작업)로 세척 후 사용해 주시기 바랍니다.",
        "r3": "세척 완료 또는 음식물을 담았던 제품은 위생상 재판매가 불가하므로 단순변심 반품이 불가합니다.",
    },
}

ISLAND_KEYWORDS = ["제주", "서귀포", "울릉", "백령", "연평", "대청", "덕적", "자월", "영흥", "완도", "진도", "신안", "흑산", "비금", "도초", "임자", "자은", "암태", "안좌", "팔금", "추자", "우도", "거문", "욕지", "사량", "조도", "선유", "어청", "위도"]


def get_upcoming_events(ref_date):
    upcoming = []
    for ev in SEASONAL_EVENTS:
        try_date = datetime(ref_date.year, ev["month"], ev["day"]).date()
        if try_date < ref_date:
            try_date = datetime(ref_date.year + 1, ev["month"], ev["day"]).date()

        d_day = (try_date - ref_date).days
        prep_start = try_date - timedelta(days=28)
        prep_end = try_date - timedelta(days=21)

        if d_day <= 7:
            action_status = "🔥 [막바지 당일발송 피크] 지금 즉시 재고/품절 집중 관리!"
            urgency = "high"
        elif 14 <= d_day <= 35:
            action_status = "🚨 [황금 소싱 타이밍! (3~4주 전)] 지금 바로 상품 등록 & 블로그 포스팅하세요!"
            urgency = "golden"
        elif 7 < d_day < 14:
            action_status = "⚡ [집중 홍보 주간 (1~2주 전)] 블로그/카페 인포그래픽 홍보글을 집중 업로드하세요!"
            urgency = "medium"
        else:
            action_status = f"⏳ 사전 준비 대기 (권장 소싱 시작일: {prep_start.strftime('%m월 %d일')}부터)"
            urgency = "normal"

        upcoming.append({
            "event_date": try_date,
            "d_day": d_day,
            "name": ev["name"],
            "items": ev["items"],
            "keywords": ev["keywords"],
            "prep_window": f"{prep_start.strftime('%m/%d')} ~ {prep_end.strftime('%m/%d')}",
            "action_status": action_status,
            "urgency": urgency,
            "month": ev["month"],
            "day": ev["day"],
        })

    return sorted(upcoming, key=lambda x: x["d_day"])


upcoming_list = get_upcoming_events(today)

# ==========================================
# 2. 구글 시트 연동 설정 (에러 진단 + 빈 행/열 자동 정리 + 수수료 5.85% 통일)
# ==========================================
DEFAULT_FEE_RATE = 5.85  # 시트 메모 기준 통일 (매출 등급·유입 경로에 따라 변동 가능)
SHEET_BASE_URL = "https://docs.google.com/spreadsheets/d/12g0e-ER14x2cyx2ipEAluZjHU5FAxUNpKIrg6sP1jiI"
PRODUCT_SHEET_NAME = "상품관리_및_장부"  # 구글 시트 하단 탭 이름이 다르면 여기만 수정하세요
csv_url = f"{SHEET_BASE_URL}/gviz/tq?tqx=out:csv&sheet={quote(PRODUCT_SHEET_NAME)}"
csv_url_fallback = f"{SHEET_BASE_URL}/export?format=csv&gid=0"

monthly_sheet_name = quote("월별_수익지출_요약")
monthly_csv_url = f"{SHEET_BASE_URL}/gviz/tq?tqx=out:csv&sheet={monthly_sheet_name}"


@st.cache_data(ttl=60, show_spinner=False)
def load_data(url):
    resp = requests.get(url, timeout=10)
    resp.raise_for_status()
    if "accounts.google.com" in resp.url or "<html" in resp.text[:200].lower():
        raise ValueError("구글 시트 공유 권한이 '링크가 있는 모든 사용자(뷰어)'가 아닙니다.")
    df_loaded = pd.read_csv(StringIO(resp.content.decode("utf-8-sig")))
    df_loaded.columns = df_loaded.columns.astype(str).str.strip()
    df_loaded = df_loaded.loc[:, ~df_loaded.columns.str.match(r"^Unnamed")]
    df_loaded = df_loaded.dropna(how="all")
    return df_loaded


def safe_url_val(val, fallback="https://smartstore.naver.com/"):
    if val is None or pd.isna(val):
        return fallback
    s = str(val).strip()
    return s if s.startswith("http") else fallback


def extract_extra_urls(memo_text, primary_url=""):
    if not memo_text or pd.isna(memo_text):
        return []
    found = re.findall(r"https?://[^\s,·)]+", str(memo_text))
    prim = str(primary_url).strip()
    return list(dict.fromkeys([u.strip() for u in found if u.strip() != prim]))


def extract_min_price_warning(memo_text):
    if not memo_text or pd.isna(memo_text):
        return 0
    txt = str(memo_text)
    m_mult = re.search(r"판매준수가[^0-9]*[0-9,]+\s*[×xX*]\s*\d+\s*=\s*([0-9,]+)", txt)
    if m_mult:
        return int(m_mult.group(1).replace(",", ""))
    m_single = re.search(r"판매준수가\s*([0-9,]+)\s*원", txt)
    if m_single:
        return int(m_single.group(1).replace(",", ""))
    m_tag = re.search(r"준수가\s*[:：]?\s*([0-9,]+)\s*원", txt)
    if m_tag:
        return int(m_tag.group(1).replace(",", ""))
    return 0


def clean_short_name(p_name):
    s = re.sub(r"\[.*?\]|\(.*?\)|★|☆|♥|♡", " ", str(p_name or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s or str(p_name or "상품")


def extract_cutoff_phrase(facts_d, default_msg="도매처 출고 마감 시간 확인 후 안내"):
    cut = facts_d.get("cutoff", "") if isinstance(facts_d, dict) else ""
    return cut if cut else default_msg


def suggest_gift_by_category(cat_name):
    if "오일" in cat_name and "통조림" in cat_name:
        return "선물용 쇼핑백 + 안전 포장재", 1500, 3900
    if "오일" in cat_name:
        return "선물용 쇼핑백 + 계량/따개 캡", 1500, 3900
    if "가공식품" in cat_name:
        return "선물용 쇼핑백 + 안전 캔오프너", 1500, 3900
    if "일반식품" in cat_name:
        return "선물용 부직포 가방 + 감사 카드", 1200, 3500
    if "캠핑" in cat_name:
        return "전용 방수 파우치 + S자 고리 4개", 1800, 4900
    if "소형가전" in cat_name:
        return "보조 충전 케이블 + 전용 파우치", 1600, 4500
    return "전용 정리 파우치 + 기본 소모품", 1500, 3900


def suggest_hooks_by_category(cat_name, p_name):
    short = clean_short_name(p_name)[:28]
    if "식품" in cat_name:
        return (
            f"{short}, 용량·보관·소비기한 확인이 번거로워 고민하셨나요?",
            "도매처 라벨 기준 식품유형·원재료·알레르기·소비기한을 투명하게 정리해 안내합니다.",
            "파손·오배송 의심 시 송장·박스 사진 접수 후 교환·환불 절차를 안내드립니다.",
        )
    if "소형가전" in cat_name:
        return (
            f"비슷해 보이는 {short} 샀다가 금방 고장 나고 후회하셨나요?",
            "KC·전파인증 여부와 권장 충전 규격을 미리 안내하고 초기 불량 확인 절차를 지원합니다.",
            "초기 불량 확인 시 사진·영상 접수 후 교환·환불 절차를 안내드립니다.",
        )
    if "캠핑" in cat_name:
        return (
            f"{short}, 무겁고 설치가 불편해 캠핑 가서 고생하셨나요?",
            "실제 규격·무게·구성품과 공정 특성을 투명하게 안내해 실패 없는 준비를 돕습니다.",
            "수령 직후 실내 검수 시 초기 불량 확인 및 교환 절차를 안내드립니다.",
        )
    return (
        f"비슷한 {short} 중에서 어떤 구성을 골라야 할지 고민하셨나요?",
        "사이즈·소재·구성품과 교환 기준을 상세페이지에 꼼꼼히 정리해 안내합니다.",
        "초기 불량·오배송 시 사진 접수 후 교환·환불 절차를 안내드립니다.",
    )


def suggest_thumb_badges(cat_name, facts_d, bundle_mode):
    cut = facts_d.get("cutoff", "") if isinstance(facts_d, dict) else ""
    m_c = re.search(r"(\d{1,2})시", cut)
    tl = f"🚀 {m_c.group(1)}시출고" if m_c else ("🎁 선물세트" if "식품" in cat_name else "✨ 추천구성")
    if bundle_mode == "combo":
        tr = "조합\n세트"
        btm = "실속 2종 조합 구성 · 상세 표기 확인"
    elif bundle_mode == "double":
        tr = "2세트\n구성"
        btm = "넉넉한 2세트 실속 구성 안내"
    elif "식품" in cat_name:
        tr = "실속\n구성"
        btm = f"{facts_d['volume']} · 상세 고시 확인" if facts_d.get("volume") else "가정용 · 선물용 추천 구성"
    else:
        tr = "실용\n추천"
        btm = "상세 규격·구성품 확인 후 주문"
    return tl, tr, btm


def suggest_claim_cat(cat_name, p_name):
    low = f"{cat_name} {p_name}".lower()
    if "식품" in cat_name:
        return "🥫 식품·오일·통조림·선물세트류"
    if "캠핑" in cat_name or "우드" in low or "가구" in low:
        return "⛺ 우드·캠핑·인테리어 가구류"
    if "소형가전" in cat_name:
        return "⚡ 소형가전·충전식·전자기기류"
    if any(k in low for k in ["의류", "잠옷", "담요", "파우치", "가방", "방석", "매트"]):
        return "👗 의류·패브릭·침구·잡화류"
    if any(k in low for k in ["텀블러", "식기", "머그", "냄비", "주방", "도시락"]):
        return "🍽️ 주방·식기·생활리빙 용품"
    return "🥫 식품·오일·통조림·선물세트류"


# ==========================================
# 3. 도매처 품절 · 가격인상 · 도매가 인하(특가 찬스) · 로그인 벽 감지 함수
# ==========================================
def check_wholesale_status(url, recorded_wholesale_price=0, selling_price=0, fee_rate=DEFAULT_FEE_RATE, shipping_cost=0, deduct_shipping=True):
    if not url or pd.isna(url) or not str(url).startswith("http"):
        return "⚪ 링크 미입력", "도매처 URL을 입력해주세요."

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    }

    sold_out_keywords = [
        "품절", "일시품절", "판매종료", "판매중지", "재고없음",
        "구매불가", "단종", "삭제된 상품", "존재하지 않는 상품",
        "현재 판매중인 상품이 아닙니다", "판매가 종료", "sold out", "out of stock",
    ]

    try:
        resp = requests.get(str(url), headers=headers, timeout=8, verify=False)
        if resp.status_code == 404:
            return "🔴 링크 삭제 (404)", "페이지가 사라졌습니다. 즉시 스토어 품절 처리 & 블로그 링크 교체 필요!"
        elif resp.status_code != 200:
            return f"🟡 접속 확인 필요 ({resp.status_code})", "사이트 보안 또는 일시적 오류 (직접 클릭해 확인 권장)"

        soup = BeautifulSoup(resp.text, "html.parser")
        for script in soup(["script", "style"]):
            script.decompose()
        page_text = soup.get_text(separator=" ").lower()

        detected = [kw for kw in sold_out_keywords if kw in page_text]
        if detected:
            return "🔴 품절/종료 의심", f"감지된 단어: {', '.join(detected[:3])}"

        is_login_wall = (
            ("로그인이 필요" in page_text)
            or ("로그인 후" in page_text and "도매" in page_text)
            or ("회원 전용" in page_text and "로그인" in page_text)
        )
        if is_login_wall:
            return "🟡 로그인 필요 (수동확인)", "로그인해야 도매가·재고가 보이는 폐쇄형 도매처입니다. 링크를 열어 직접 확인하세요."

        if selling_price > 0 and recorded_wholesale_price > 0:
            est_fee = int(round(selling_price * (fee_rate / 100)))
            eff_ship = shipping_cost if deduct_shipping else 0
            est_margin = selling_price - recorded_wholesale_price - eff_ship - est_fee
            margin_pct = (est_margin / selling_price) * 100
            if margin_pct < 10.0:
                return "🟠 역마진/저마진 주의", f"현재 마진율 {margin_pct:.1f}% (순수익 {est_margin:,}원, 배송비 {eff_ship:,}원 반영) - 판매가 인상 권장!"

        if recorded_wholesale_price > 1000:
            price_matches = re.findall(r"([1-9][0-9]{0,2}(?:,[0-9]{3})+)\s*원", page_text)
            extracted_prices = [int(p.replace(",", "")) for p in price_matches]

            if "domesin.com" in str(url).lower() and not extracted_prices:
                return "🟡 도매의신 수동확인 권장", "비로그인 상태에서는 도매가·재고가 가려질 수 있어 직접 클릭 확인을 권장합니다."

            higher_candidates = [
                p for p in extracted_prices
                if int(recorded_wholesale_price * 1.05) <= p <= int(recorded_wholesale_price * 1.6)
            ]
            lower_candidates = [
                p for p in extracted_prices
                if int(recorded_wholesale_price * 0.5) <= p <= int(recorded_wholesale_price * 0.94)
            ]

            if higher_candidates and recorded_wholesale_price not in extracted_prices:
                suspect_price = min(higher_candidates, key=lambda x: abs(x - recorded_wholesale_price))
                diff = suspect_price - recorded_wholesale_price
                return "🟠 도매가 인상 의심", f"시트원가({recorded_wholesale_price:,}원) 대비 페이지 내 {suspect_price:,}원(+{diff:,}원 인상) 감지됨"

            if lower_candidates and recorded_wholesale_price not in extracted_prices:
                drop_price = max(lower_candidates)
                save_amt = recorded_wholesale_price - drop_price
                return "🔵 도매가 인하 찬스!", f"시트원가({recorded_wholesale_price:,}원) 대비 {drop_price:,}원(-{save_amt:,}원 인하) 감지! 카페 특가 이벤트 찬스!"

        return "🟢 정상 판매중", "특이사항 없음 (단, 폐쇄형 도매몰은 주기적 수동 확인 권장)"

    except Exception as e:
        return "🟡 연결 지연/오류", f"수동 확인 필요 ({type(e).__name__})"


def scan_competitor_page(url, my_price):
    if not url or not str(url).startswith("http"):
        return "⚪ URL 미입력", 0, "경쟁사 URL을 입력하세요."
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122.0.0.0 Safari/537.36"
    }
    try:
        resp = requests.get(str(url), headers=headers, timeout=8, verify=False)
        if resp.status_code != 200:
            return f"🟡 수동 확인 ({resp.status_code})", 0, "보안 정책으로 직접 클릭해 가격을 비교하세요."
        soup = BeautifulSoup(resp.text, "html.parser")
        for s in soup(["script", "style"]):
            s.decompose()
        txt = soup.get_text(separator=" ")
        prices = [int(p.replace(",", "")) for p in re.findall(r"([1-9][0-9]{0,2}(?:,[0-9]{3})+)\s*원", txt)]
        valid_prices = [p for p in prices if int(my_price * 0.4) <= p <= int(my_price * 2.0)]
        if valid_prices:
            comp_p = min(valid_prices, key=lambda x: abs(x - my_price))
            diff = my_price - comp_p
            if diff > 0:
                return "🔴 경쟁사 더 저렴!", comp_p, f"경쟁사가 내 스토어보다 {diff:,}원 더 싸게 판매 중!"
            elif diff < 0:
                return "🟢 내 스토어 최저가 우위", comp_p, f"내가 경쟁사보다 {abs(diff):,}원 더 저렴합니다!"
            else:
                return "🟡 가격 동일", comp_p, "경쟁사와 판매가가 동일합니다."
        return "🟡 가격 자동추출 불가", 0, "동적 로딩 페이지입니다. 링크를 열어 확인하세요."
    except Exception as e:
        return "🟡 접속 지연", 0, f"직접 확인 필요 ({type(e).__name__})"


# ==========================================
# 4. 원클릭 클립보드 복사 박스 헬퍼 함수
# ==========================================
def render_copy_box(title_label, content_text, box_id, btn_color="#03c75a", height=220, display_text=None):
    escaped_text = (
        content_text.replace("\\", "\\\\")
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    shown_raw = display_text if display_text is not None else content_text
    html_display = shown_raw.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
    comp_code = f"""
    <!DOCTYPE html>
    <html>
    <head>
    <meta charset="utf-8">
    <style>
        body {{ margin: 0; padding: 0; font-family: 'Malgun Gothic', 'Apple SD Gothic Neo', sans-serif; background: transparent; }}
        .box-wrap {{
            background-color: #ffffff;
            border: 2px solid {btn_color};
            border-radius: 10px;
            padding: 14px;
            box-sizing: border-box;
        }}
        .top-row {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 10px;
            gap: 10px;
        }}
        .box-title {{ font-size: 14.5px; font-weight: 900; color: #111827; }}
        .copy-btn {{
            background-color: {btn_color}; color: #ffffff; border: none;
            padding: 8px 16px; border-radius: 6px; font-size: 13px; font-weight: 800;
            cursor: pointer; white-space: nowrap;
        }}
        .copy-btn:hover {{ opacity: 0.9; }}
        .content-area {{
            background-color: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px;
            padding: 12px; font-size: 13.5px; color: #1e293b; line-height: 1.65;
            max-height: {height - 85}px; overflow-y: auto;
        }}
        .msg-toast {{ display: none; font-size: 12.5px; font-weight: 800; color: #16a34a; margin-left: 8px; }}
    </style>
    </head>
    <body>
        <div class="box-wrap">
            <div class="top-row">
                <div>
                    <span class="box-title">{title_label}</span>
                    <span id="msg_{box_id}" class="msg-toast">✅ 복사 완료! (Ctrl+V)</span>
                </div>
                <button class="copy-btn" onclick="copyText_{box_id}()">📋 원클릭 복사하기</button>
            </div>
            <div class="content-area">{html_display}</div>
        </div>
        <script>
        function copyText_{box_id}() {{
            const rawText = `{escaped_text}`;
            if (navigator.clipboard && navigator.clipboard.writeText) {{
                navigator.clipboard.writeText(rawText).then(() => showToast_{box_id}()).catch(() => fallbackCopy_{box_id}(rawText));
            }} else {{
                fallbackCopy_{box_id}(rawText);
            }}
        }}
        function fallbackCopy_{box_id}(text) {{
            const ta = document.createElement('textarea');
            ta.value = text;
            document.body.appendChild(ta);
            ta.select();
            document.execCommand('copy');
            document.body.removeChild(ta);
            showToast_{box_id}();
        }}
        function showToast_{box_id}() {{
            const el = document.getElementById('msg_{box_id}');
            el.style.display = 'inline';
            setTimeout(() => {{ el.style.display = 'none'; }}, 3500);
        }}
        </script>
    </body>
    </html>
    """
    components.html(comp_code, height=height, scrolling=False)


# ==========================================
# 5. 데이터 로드 및 사이드바 전역 상품 선택기 구성
# ==========================================
try:
    sheet_load_error = None
    sheet_load_warning = None

    with st.spinner("구글 시트 데이터를 불러오는 중입니다..."):
        try:
            df = load_data(csv_url)
        except Exception as e1:
            try:
                df = load_data(csv_url_fallback)
            except Exception as e2:
                df = pd.DataFrame()
                sheet_load_error = f"탭명({PRODUCT_SHEET_NAME}) 실패: {e1} / gid=0 실패: {e2}"

        try:
            df_monthly_raw = load_data(monthly_csv_url)
        except Exception:
            df_monthly_raw = pd.DataFrame()

    required_cols = ["상품명", "도매처링크", "도매원가", "판매가"]
    if not df.empty and "상품명" in df.columns:
        df = df[df["상품명"].notna() & (df["상품명"].astype(str).str.strip() != "")].reset_index(drop=True)

    if df.empty or not all(col in df.columns for col in required_cols):
        if sheet_load_error:
            sheet_load_warning = f"⚠️ 구글 시트 연동 실패 (임시 샘플 표시 중): {sheet_load_error}"
        else:
            sheet_load_warning = f"⚠️ 필수 열 누락 또는 빈 시트 (현재 읽힌 열: {list(df.columns)}) — 임시 샘플 표시 중"

        df = pd.DataFrame([
            {
                "상품명": "캠핑용 초경량 감성 우드 롤테이블",
                "도매처명": "도매꾹",
                "도매처링크": "https://domeggook.com/",
                "스마트스토어링크": "https://smartstore.naver.com/",
                "도매원가": 16500,
                "판매가": 28900,
                "배송비": 3000,
                "블로그홍보링크": "https://blog.naver.com/myblog/1001",
                "누적판매수량": 18,
                "광고및기타지출": 15000,
                "메모": "",
            },
            {
                "상품명": "차량용 무선 초강력 미니 청소기",
                "도매처명": "오너클랜",
                "도매처링크": "https://ownerclan.com/",
                "스마트스토어링크": "https://smartstore.naver.com/",
                "도매원가": 12000,
                "판매가": 21900,
                "배송비": 3000,
                "블로그홍보링크": "https://cafe.naver.com/mycafe/2002",
                "누적판매수량": 25,
                "광고및기타지출": 20000,
                "메모": "",
            },
            {
                "상품명": "충전식 손난로 보조배터리 10000mAh",
                "도매처명": "도매매",
                "도매처링크": "https://domemedb.domeggook.com/",
                "스마트스토어링크": "https://smartstore.naver.com/",
                "도매원가": 8900,
                "판매가": 17900,
                "배송비": 3000,
                "블로그홍보링크": "https://blog.naver.com/myblog/1003",
                "누적판매수량": 42,
                "광고및기타지출": 30000,
                "메모": "",
            },
            {
                "상품명": "크리스마스 미니 트리 LED 풀세트",
                "도매처명": "도매꾹",
                "도매처링크": "https://domeggook.com/",
                "스마트스토어링크": "https://smartstore.naver.com/",
                "도매원가": 14000,
                "판매가": 26900,
                "배송비": 3000,
                "블로그홍보링크": "https://blog.naver.com/myblog/1004",
                "누적판매수량": 30,
                "광고및기타지출": 25000,
                "메모": "",
            },
            {
                "상품명": "겨울 방한 가습기 대용량 무드등",
                "도매처명": "오너클랜",
                "도매처링크": "https://ownerclan.com/",
                "스마트스토어링크": "https://smartstore.naver.com/",
                "도매원가": 11500,
                "판매가": 22500,
                "배송비": 3000,
                "블로그홍보링크": "https://cafe.naver.com/mycafe/2005",
                "누적판매수량": 2,
                "광고및기타지출": 18000,
                "메모": "",
            },
        ])

    if df_monthly_raw.empty or "기준월" not in df_monthly_raw.columns:
        df_monthly_raw = pd.DataFrame([
            {"기준월": "2026-09", "총매출액": 1850000, "도매원가합계": 1020000, "네이버수수료합계": 108225, "광고및기타지출": 80000, "최종순수익": 641775, "수익률": "34.7%"},
            {"기준월": "2026-10", "총매출액": 2420000, "도매원가합계": 1310000, "네이버수수료합계": 141570, "광고및기타지출": 95000, "최종순수익": 873430, "수익률": "36.1%"},
            {"기준월": "2026-11", "총매출액": 3082000, "도매원가합계": 1618300, "네이버수수료합계": 180297, "광고및기타지출": 100000, "최종순수익": 1183403, "수익률": "38.4%"},
        ])

    def clean_num(series, default=0):
        if series is None:
            return pd.Series([default] * len(df))
        return pd.to_numeric(series.astype(str).str.replace(r"[^0-9.-]", "", regex=True), errors="coerce").fillna(default)

    df["도매원가_num"] = clean_num(df.get("도매원가"), 0)
    df["판매가_num"] = clean_num(df.get("판매가"), 0)
    df["배송비_num"] = clean_num(df.get("배송비"), 3000)
    df["누적판매수량_num"] = clean_num(df.get("누적판매수량"), 0)
    df["광고및기타지출_num"] = clean_num(df.get("광고및기타지출"), 0)
    df["메모_str"] = df.get("메모", pd.Series([""] * len(df))).fillna("").astype(str)

    df["상품선택"] = (
        df.index.astype(str)
        + " | ["
        + df.get("도매처명", pd.Series(["기본"] * len(df))).astype(str)
        + "] "
        + df["상품명"].astype(str)
    )
    MANUAL_LABEL = "➕ [직접 수동 입력 / 신규 상품 작성]"
    product_list = [MANUAL_LABEL] + df["상품선택"].tolist()

    with st.sidebar:
        st.markdown("## 🛒 위탁판매 컨트롤 타워")
        st.caption(f"📅 오늘: {today.strftime('%Y-%m-%d')} (56대 기능 · 전역 상품연동판)")
        st.markdown("---")

        # 전역 작업 상품 선택기 (여기 1곳만 바꾸면 메뉴 1~5 개별 탭 전체 연동)
        if ("global_prod_sel" not in st.session_state) or (st.session_state["global_prod_sel"] not in product_list):
            st.session_state["global_prod_sel"] = product_list[1] if len(product_list) > 1 else product_list[0]

        global_prod_sel = st.selectbox(
            "📌 현재 작업 상품 (전체 탭 동시 적용)",
            product_list,
            key="global_prod_sel",
            help="여기서 상품 1개만 바꾸면 메뉴 1~5의 모든 개별 상품 탭이 동시에 갱신됩니다.",
        )

        if global_prod_sel != MANUAL_LABEL:
            G_HAS_PROD = True
            G_IDX = int(global_prod_sel.split(" | ")[0])
            G_ROW = df.iloc[G_IDX]
            G_NAME = str(G_ROW.get("상품명", "")).strip()
            G_VENDOR = str(G_ROW.get("도매처명", "기본")).strip() or "기본"
            G_W_PRICE = max(0, int(G_ROW.get("도매원가_num", 0)))
            G_S_PRICE = max(0, int(G_ROW.get("판매가_num", 0)))
            G_SHIP = max(0, int(G_ROW.get("배송비_num", 3000)))
            G_QTY = max(0, int(G_ROW.get("누적판매수량_num", 0)))
            G_AD = max(0, int(G_ROW.get("광고및기타지출_num", 0)))
            G_W_URL = "" if pd.isna(G_ROW.get("도매처링크")) else str(G_ROW.get("도매처링크", "")).strip()
            G_S_URL = safe_url_val(G_ROW.get("스마트스토어링크"))
            G_B_URL = "" if pd.isna(G_ROW.get("블로그홍보링크")) else str(G_ROW.get("블로그홍보링크", "")).strip()
            G_MEMO = str(G_ROW.get("메모_str", ""))
            G_SIG = f"{G_IDX}_{G_NAME}"
        else:
            G_HAS_PROD = False
            G_IDX = -1
            G_ROW = None
            G_NAME = "캠핑용 초경량 감성 우드 롤테이블"
            G_VENDOR = "수동입력"
            G_W_PRICE = 16500
            G_S_PRICE = 28900
            G_SHIP = 3000
            G_QTY = 1
            G_AD = 0
            G_W_URL = ""
            G_S_URL = "https://smartstore.naver.com/"
            G_B_URL = ""
            G_MEMO = ""
            G_SIG = "manual_default"

        G_HASH = hashlib.md5(G_SIG.encode()).hexdigest()[:8]

        def _gk(suffix):
            return f"gp_{G_HASH}_{suffix}"

        G_CAT = detect_category(G_NAME, G_MEMO)
        G_BUNDLE = detect_bundle_mode(G_NAME, G_MEMO)
        G_BUNDLE_MAP = {"combo": "서로 다른 제품 조합 세트", "double": "동일 제품 2세트", "single": "단품"}
        G_BUNDLE_LBL = G_BUNDLE_MAP.get(G_BUNDLE, "단품")
        G_FACTS = _extract_facts(G_NAME, G_MEMO, G_SHIP)
        G_MIN_P = int(G_FACTS.get("min_price", 0) or extract_min_price_warning(G_MEMO))
        G_EXTRA_URLS = extract_extra_urls(G_MEMO, G_W_URL)
        G_SHORT_NAME = clean_short_name(G_NAME)
        G_CUTOFF = extract_cutoff_phrase(G_FACTS)
        G_DEFAULT_ORIG = int(G_S_PRICE * 1.35 // 100 * 100) if G_S_PRICE > 0 else 0

        g_est_fee = int(round(G_S_PRICE * (DEFAULT_FEE_RATE / 100)))
        g_est_net = G_S_PRICE - G_W_PRICE - G_SHIP - g_est_fee
        g_est_pct = (g_est_net / G_S_PRICE * 100) if G_S_PRICE > 0 else 0.0

        min_badge = f" · 준수가 {G_MIN_P:,}원" if G_MIN_P > 0 else ""
        st.caption(
            f"**분류:** `{G_CAT}` / `{G_BUNDLE_LBL}`\n\n"
            f"**판매가:** {G_S_PRICE:,}원 · **원가:** {G_W_PRICE:,}원 · **배송비:** {G_SHIP:,}원{min_badge}"
        )
        sb_links = []
        if G_W_URL.startswith("http"):
            sb_links.append(f"[🔗 도매처]({G_W_URL})")
        for ex_i, ex_u in enumerate(G_EXTRA_URLS):
            sb_links.append(f"[🔗 보조{ex_i + 1}]({ex_u})")
        if G_S_URL.startswith("http"):
            sb_links.append(f"[🏪 스토어]({G_S_URL})")
        if sb_links:
            st.caption(" · ".join(sb_links))

        st.markdown("---")

        main_menu = st.radio(
            "📂 작업할 워크스페이스를 선택하세요",
            [
                "📅 1. 가이드북·루틴·소싱·고시치트시트",
                "🚨 2. 품절·특가찬스·성적표·좀비진단",
                "📦 3. 발주·대체발송·반품·리뷰카드",
                "🎨 4. 마케팅·사진세탁·발행스케줄러",
                "💰 5. 장부·묶음세트스튜디오·세무체크",
            ],
        )

        st.markdown("---")
        next_ev = upcoming_list[0]
        st.info(
            f"🔔 **가장 가까운 시즌 대목**\n\n"
            f"**D-{next_ev['d_day']} | {next_ev['name']}**\n"
            f"({next_ev['event_date'].strftime('%m월 %d일')})"
        )
        st.markdown(f"👉 **[구글 시트 장부 바로 열기]({SHEET_BASE_URL}/edit)**")
        if st.button("🔄 구글 시트 데이터 새로고침", use_container_width=True):
            st.cache_data.clear()
            st.rerun()

    st.title("🛒 스마트스토어 위탁판매 & 블로그 올인원 ERP (전역 상품연동 마스터판)")
    if not HAS_COPY_ASSISTANT:
        st.warning("⚠️ `copy_assistant.py`를 찾지 못해 기본 규칙 모드로 동작 중입니다. 같은 폴더에 `copy_assistant.py`가 있는지 확인하세요.")
    if sheet_load_warning:
        st.error(sheet_load_warning)

    with st.container(border=True):
        mode_tag = "📝 직접 입력 모드" if not G_HAS_PROD else f"📌 전역 적용 중 · [{G_VENDOR}]"
        min_txt = f" | ⚠️ **판매준수가:** {G_MIN_P:,}원" if G_MIN_P > 0 else ""
        top_links = []
        if G_W_URL.startswith("http"):
            top_links.append(f"[🔗 도매처 원본 열기]({G_W_URL})")
        for ex_i, ex_u in enumerate(G_EXTRA_URLS):
            top_links.append(f"[🔗 보조링크{ex_i + 1} 열기]({ex_u})")
        if G_S_URL.startswith("http"):
            top_links.append(f"[🏪 스마트스토어 열기]({G_S_URL})")
        top_link_str = " · ".join(top_links) if top_links else "링크 미입력"
        st.markdown(
            f"**{mode_tag}** **`{G_NAME}`**  \n"
            f"카테고리: `{G_CAT}` · 구성: `{G_BUNDLE_LBL}` · 판매가 **{G_S_PRICE:,}원** · 도매원가 **{G_W_PRICE:,}원** · "
            f"무료배송 기준 추정 순마진 **{g_est_net:,}원({g_est_pct:.1f}%)** *(수수료 {DEFAULT_FEE_RATE}% 가정)*{min_txt}  \n"
            f"{top_link_str}"
        )

    golden_events = [e for e in upcoming_list if e["d_day"] <= 38]
    if golden_events:
        ge = golden_events[0]
        st.warning(
            f"🔔 **[자동 소싱 레이더] D-{ge['d_day']} {ge['name']} ({ge['event_date'].strftime('%m월 %d일')})** — "
            f"{ge['action_status']} | **추천 품목:** {ge['items']}"
        )
         # ==================================================================================
    # MENU 1: 📅 가이드북·루틴·소싱·고시치트시트
    # ==================================================================================
    if main_menu == "📅 1. 가이드북·루틴·소싱·고시치트시트":
        sub_guide, sub_s0, sub_s1, sub_s2, sub_s3, sub_s4, sub_s5, sub_s6, sub_reg = st.tabs([
            "📖 1. [필독] 실전 가이드북 & 시트 리셋법",
            "✅ 2. 일일 루틴 & 성장 로드맵 트래커",
            "📅 3. 연간 시즌 소싱 달력",
            "🎯 4. 소싱 GO/STOP 판독기",
            "🛡️ 5. KC인증·식약처 판독기",
            "📦 6. 소량 사입 전환 판독기",
            "🤝 7. 동일 도매처 합배송 매칭",
            "📋 8. 원산지 & 상품정보제공고시 치트시트",
            "🧭 9. 스마트스토어 등록 따라하기",
        ])

        with sub_guide:
            st.subheader("📖 스마트스토어 위탁판매 & 앱 200% 활용 마스터 가이드북")
            st.write("처음 시작하실 때 헷갈리지 않도록 **① 예시 상품 리셋 및 시트 작성 규칙**, **② 필수 연결 사이트 6곳 사용법**, **③ 물건 하나를 소싱해 올리는 A to Z 정석 순서**를 정리했습니다.")

            g_col1, g_col2 = st.columns(2, gap="large")
            with g_col1:
                with st.container(border=True):
                    st.markdown("#### 🧹 STEP 1. 구글 시트 리셋 & 연동 규칙 (오류 방지)")
                    st.markdown(
                        f"1. **[여기를 클릭해 내 구글 시트 열기]({SHEET_BASE_URL}/edit)**로 이동합니다.\n"
                        "2. 시트 우측 상단 녹색 **[공유]** 버튼 클릭 ➔ 일반 액세스를 **'링크가 있는 모든 사용자(뷰어)'**로 설정합니다.\n"
                        "3. 하단 **`상품관리_및_장부`** 탭에서 **1행(제목 줄)**은 띄어쓰기 없이 유지하세요.\n"
                        "   - 필수 4열: `상품명`, `도매처링크`, `도매원가`, `판매가` (전체 14열 권장: `상품명`, `도매처명`, `도매처링크`, `스마트스토어링크`, `도매원가`, `판매가`, `배송비`, `블로그홍보링크`, `누적판매수량`, `광고및기타지출`, `예상순수익`, `상품코드`, `예상 순마진(1개)`, `메모`)\n"
                        "4. **2행**부터 실제 소싱 상품을 입력하고, K열(`예상순수익`) 수식은 지우지 마세요.\n"
                        "5. 세트/조합 상품은 `메모` 칸에 **`[준수가: OO,OOO원]`**과 **보조 상품 URL(`https://...`)**을 함께 적어야 앱이 준수가 경고와 보조 상품 품절 스캔을 모두 수행합니다.\n"
                        "6. 시트 수정 후 왼쪽 사이드바의 **[🔄 구글 시트 데이터 새로고침]** 버튼을 눌러 반영하세요.\n"
                        "7. 왼쪽 사이드바의 **`📌 현재 작업 상품`**에서 상품 1개만 고르면 메뉴 1~5의 개별 상품 탭이 동시에 바뀝니다."
                    )

                with st.container(border=True):
                    st.markdown("#### 🔗 STEP 2. 함께 열어두고 쓰는 필수 외부 사이트 6곳 바로가기")
                    st.markdown(
                        "- 🏪 **[네이버 스마트스토어 센터](https://sell.smartstore.naver.com/)**: 상품 등록, 신규 주문 엑셀 다운로드, 송장 일괄 발송 처리\n"
                        "- 📦 **[도매매 (도매꾹 1개 단품 위탁전용)](https://domemedb.domeggook.com/)**: 재고 없이 1개씩 고객 주소로 바로 쏴주는 대표 위탁 도매처\n"
                        "- 📦 **[오너클랜 (위탁 도매 플랫폼)](https://ownerclan.com/)**: 생활용품·캠핑·소형가전 위탁 발주 도매처\n"
                        "- 🛡️ **[제품안전정보센터 (KC인증 조회)](https://www.safetykorea.kr/)**: 도매처 상세페이지의 KC인증 번호가 유효한지 검색\n"
                        "- 📻 **[국립전파연구원 (전파인증 조회)](https://www.rra.go.kr/)**: 무선·배터리·USB 제품 적합등록 번호 조회\n"
                        "- 🌿 **[초록누리 (생활화학제품 신고 조회)](https://ecolife.me.go.kr/)**: 방향제·세정제·제습제 환경부 신고번호 조회"
                    )

            with g_col2:
                with st.container(border=True):
                    st.markdown("#### 🚀 STEP 3. 물건 하나를 골라 스마트스토어 & 블로그에 올리는 8단계 공식 순서")
                    st.markdown(
                        "**1단계 [아이템 발굴]:** 본 메뉴 **[3. 연간 시즌 소싱 달력]**에서 현재 `D-25 ~ D-35(3~4주 전 황금 타이밍)`인 시즌 품목을 확인하고 도매처에서 상품을 찾습니다.\n\n"
                        "**2단계 [안전·마진·권리 판독]:** 왼쪽 사이드바에서 상품을 고른 뒤 **[4. 소싱 GO/STOP 판독기]**와 **[5. KC인증·식약처 판독기]**로 검사하고, 실존 브랜드는 온라인 판매 및 이미지 사용 허용 여부를 확인합니다. (로그인형 폐쇄 도매몰은 장바구니 합배송 여부도 직접 확인 권장)\n\n"
                        "**3단계 [묶음세트 & 판매가 설계]:** **[💰 5번 메뉴 ➔ 4번 탭(묶음세트 기획 스튜디오)]**에서 본품+사은품 세트 구성과 `19,800원` 같은 **심리적 단수 판매가**를 결정합니다. (준수가 미만 쿠폰 할인 금지)\n\n"
                        "**4단계 [사진 세탁 & 썸네일 제작]:** 도매처 대표 사진을 다운받아 **[🎨 4번 메뉴 ➔ 4번 탭]**에서 **EXIF 세탁 & 1000x1000 배지 합성 썸네일(PNG)**로 저장합니다.\n\n"
                        "**5단계 [상세페이지 조립 & 사진 고시 추출]:** **[🎨 4번 메뉴 ➔ 1·3·5번 탭]**에서 제품 정보표 사진(조합 세트는 최대 4장)을 올려 고시·초안을 뽑고, **'3초 후킹 브릿지 이미지'**와 **'배송/클레임 방어 필독 배너'**를 다운받아 상세페이지에 넣습니다.\n\n"
                        "**6단계 [상품명·태그·고시 입력]:** **[🎨 4번 메뉴 ➔ 6번 탭]**에서 **SEO 황금 상품명**과 **검색태그 10개**를 복사해 넣고, 본 메뉴 **[8. 상품정보제공고시 치트시트]** 또는 **[9. 스마트스토어 등록 따라하기]** 탭을 열어 1~14단계를 순서대로 체크하며 등록을 완료합니다.\n\n"
                        "**7단계 [구글 시트 기록]:** 등록 완료된 내 스마트스토어 링크와 도매처 링크를 **구글 시트**에 기록합니다.\n\n"
                        "**8단계 [블로그·카페 홍보 발행]:** **[🎨 4번 메뉴 ➔ 1·6·7번 탭]**에서 **UTM 추적 링크**가 심어진 **인포그래픽 카드 + 매거진 목차 + 금지어 통과 원고**를 골든타임 시간대에 발행합니다."
                    )

        with sub_s0:
            st.subheader("✅ 하루 15분 사장님 일일 루틴 & 🏆 파워 등급 달성 실전 로드맵 트래커")
            rc1, rc2 = st.columns(2, gap="large")
            with rc1:
                st.markdown("#### ☀️ 오전 루틴 (출근 직후 5분 — 품절 방어 & 발주)")
                chk1 = st.checkbox("1️⃣ [2번 메뉴] 전체 상품 도매처 품절·가격인상·특가찬스 스캔 돌리기 (폐쇄몰은 수동 확인)", value=False, key="chk_r1")
                chk2 = st.checkbox("2️⃣ [3번 메뉴] 도매처 마감 골든타임 확인 후 신규 주문 발주 변환 (도서산간·진상고객 체크)", value=False, key="chk_r2")
                chk3 = st.checkbox("3️⃣ [2·3번 메뉴] 품절 발생 시 '1:1 대체상품 맞교환 유도' 또는 스토어 품절 & 블로그 링크 교체", value=False, key="chk_r3")

            with rc2:
                st.markdown("#### 🌙 오후/저녁 루틴 (퇴근 전 10분 — 송장·리뷰카드·마케팅)")
                chk4 = st.checkbox("4️⃣ [3번 메뉴] 도매처 출고 송장 일괄 발송 처리 & 톡톡 포토리뷰 안내 카드 전송", value=False, key="chk_r4")
                chk5 = st.checkbox("5️⃣ [4번 메뉴] 사진 세탁 + 매거진 목차 + 인포그래픽으로 블로그/카페 1포스팅 업로드", value=False, key="chk_r5")
                chk6 = st.checkbox("6️⃣ [3·5번 메뉴] 블로그/카페 문의 댓글·쪽지 답변 & 구글 시트 판매수량 업데이트", value=False, key="chk_r6")

            done_cnt = sum([chk1, chk2, chk3, chk4, chk5, chk6])
            prog_ratio = done_cnt / 6.0
            st.progress(prog_ratio, text=f"🔥 오늘의 위탁판매 대표님 루틴 달성률: {int(prog_ratio * 100)}% ({done_cnt} / 6 완료)")
            if done_cnt == 6:
                st.success("🎉 오늘 해야 할 핵심 운영·마케팅 루틴을 모두 완료하셨습니다!")

            st.markdown("---")
            st.markdown("#### 🗺️ [신규 오픈 ➔ 파워 등급] 내 스토어 성장 마일스톤 로드맵")
            st.caption("현재 어디까지 달성하셨는지 체크해 보세요! 한 단계씩 클리어하며 운영을 확장해 보세요.")
            m_step1 = st.checkbox("🌱 [Stage 1. 기반 세팅] 구글 시트 예시 데이터 리셋 & 내 실제 위탁 상품 5종 등록 완료", value=False, key="chk_m1")
            m_step2 = st.checkbox("📝 [Stage 2. 첫 유입 & 마수걸이] 블로그·카페에 인포그래픽 홍보글 10개 발행 & '첫 주문' 발주 성공!", value=False, key="chk_m2")
            m_step3 = st.checkbox("🌿 [Stage 3. 새싹 등급 & 객단가 상승] 주력 상품 30종 돌파 + 묶음세트/추가상품 세팅으로 월 순수익 30만 원 달성", value=False, key="chk_m3")
            m_step4 = st.checkbox("⚡ [Stage 4. 파워 등급 & 사입 전환] 월 100건 판매 돌파 + 베스트셀러 1종 '소량 사입' 전환으로 월 순수익 150만 원+ 달성", value=False, key="chk_m4")

            stage_cnt = sum([m_step1, m_step2, m_step3, m_step4])
            st.progress(stage_cnt / 4.0, text=f"🏆 전체 성장 로드맵 진행도: Stage {stage_cnt} / 4 클리어")

        with sub_s1:
            st.subheader("📅 연간 기념일 소싱 로드맵 & 월별 달력")
            col_cal_left, col_cal_right = st.columns([1.05, 1.35], gap="large")

            with col_cal_left:
                st.markdown("#### 🗓️ 월별 기념일 & 소싱 달력 보기")
                c_yr, c_mo = st.columns(2)
                with c_yr:
                    sel_year = st.selectbox("연도 선택", [today.year, today.year + 1], index=0, key="cal_yr")
                with c_mo:
                    sel_month = st.selectbox("월 선택 (달력 확인)", list(range(1, 13)), index=today.month - 1, format_func=lambda x: f"{x}월", key="cal_mo")

                month_events = {e["day"]: e["name"] for e in SEASONAL_EVENTS if e["month"] == sel_month}
                prep_alerts_in_month = []
                for e in SEASONAL_EVENTS:
                    ev_dt = datetime(sel_year, e["month"], e["day"]).date()
                    prep_dt = ev_dt - timedelta(days=25)
                    if prep_dt.month == sel_month:
                        prep_alerts_in_month.append((prep_dt.day, e["name"], f"{e['month']}/{e['day']}", e["items"]))

                cal_matrix = calendar.monthcalendar(sel_year, sel_month)
                rows_html = ""
                for week in cal_matrix:
                    rows_html += "<tr>"
                    for idx_day, d in enumerate(week):
                        if d == 0:
                            rows_html += '<td class="empty-cell"></td>'
                        else:
                            is_today = (sel_year == today.year and sel_month == today.month and d == today.day)
                            has_ev = d in month_events
                            has_prep = any(p[0] == d for p in prep_alerts_in_month)

                            bg_class = "cell-today" if is_today else ("cell-event" if has_ev else ("cell-prep" if has_prep else "cell-normal"))
                            day_color = "#2563eb" if idx_day == 5 else ("#dc2626" if idx_day == 6 else "#1e293b")

                            badge_html = ""
                            if is_today:
                                badge_html += '<div class="badge badge-today">오늘</div>'
                            if has_ev:
                                badge_html += '<div class="badge badge-event">🎉기념일</div>'
                            if has_prep:
                                badge_html += '<div class="badge badge-prep">🚨소싱시작</div>'

                            rows_html += f'<td class="{bg_class}"><div class="day-num" style="color:{day_color};">{d}</div>{badge_html}</td>'
                    rows_html += "</tr>"

                calendar_component_html = f"""
                <!DOCTYPE html><html><head><meta charset="utf-8">
                <style>
                    body {{ margin: 0; padding: 0; font-family: 'Malgun Gothic', sans-serif; background-color: transparent; }}
                    .cal-table {{ width: 100%; table-layout: fixed; border-collapse: collapse; background-color: #ffffff; border-radius: 10px; overflow: hidden; border: 2px solid #334155; box-shadow: 0 2px 6px rgba(0,0,0,0.12); }}
                    .cal-table th {{ background-color: #1e293b; color: #ffffff; padding: 10px 0; font-size: 13px; font-weight: 800; border: 1px solid #334155; text-align: center; }}
                    .cal-table td {{ height: 60px; vertical-align: top; padding: 6px 4px; border: 1px solid #e2e8f0; text-align: center; box-sizing: border-box; }}
                    .empty-cell {{ background-color: #f8fafc; }}
                    .cell-normal {{ background-color: #ffffff; }}
                    .cell-today {{ background-color: #dcfce7; border: 2px solid #16a34a !important; }}
                    .cell-event {{ background-color: #fee2e2; }}
                    .cell-prep {{ background-color: #fef3c7; }}
                    .day-num {{ font-size: 13px; font-weight: 800; margin-bottom: 3px; }}
                    .badge {{ font-size: 10px; font-weight: 800; padding: 2px 3px; border-radius: 4px; margin-top: 2px; line-height: 1.2; word-break: keep-all; }}
                    .badge-today {{ background-color: #16a34a; color: #ffffff; }}
                    .badge-event {{ color: #dc2626; }}
                    .badge-prep {{ color: #b45309; }}
                </style></head>
                <body>
                    <table class="cal-table">
                        <thead><tr><th>월</th><th>화</th><th>수</th><th>목</th><th>금</th><th style="color:#93c5fd;">토</th><th style="color:#fca5a5;">일</th></tr></thead>
                        <tbody>{rows_html}</tbody>
                    </table>
                </body></html>
                """
                components.html(calendar_component_html, height=65 + (len(cal_matrix) * 64), scrolling=False)
                st.caption("🟥 빨간칸: 해당 월 기념일 당일 | 🟨 노란칸: 다음 대목 3~4주 전 소싱 시작일 | 🟩 초록칸: 오늘")

                if prep_alerts_in_month:
                    st.markdown(f"##### 🚨 {sel_month}월에 미리 소싱 시작해야 할 항목 (3~4주 전 알림)")
                    for p_day, p_name, p_date_str, p_items in prep_alerts_in_month:
                        st.warning(f"**{sel_month}월 {p_day}일경 준비 시작** ➡️ **{p_name} ({p_date_str}) 대비**\n\n- **추천 소싱 품목:** {p_items}")

            with col_cal_right:
                st.markdown("#### 📋 다가오는 시즌/기념일 전체 스케줄 (D-Day 순)")
                schedule_rows = [{
                    "D-Day": f"D-{ev['d_day']}",
                    "기념일 날짜": ev["event_date"].strftime("%Y-%m-%d"),
                    "시즌 / 기념일명": ev["name"],
                    "권장 소싱 기간 (3~4주 전)": ev["prep_window"],
                    "현재 액션 상태": ev["action_status"],
                    "추천 소싱 상품군": ev["items"],
                    "블로그 추천 키워드": ev["keywords"],
                } for ev in upcoming_list]
                st.dataframe(pd.DataFrame(schedule_rows), use_container_width=True, hide_index=True, height=560)

        with sub_s2:
            st.subheader("🎯 신규 소싱 전 '시장성·수익성 5초 판독' GO / STOP 스코어보드")
            st.caption(f"🔄 사이드바 선택 상품 자동 연동: **`{G_NAME}`** · 추정 개당 순마진 `{g_est_net:,}원` (무료배송·수수료 {DEFAULT_FEE_RATE}% 가정)")
            if G_MIN_P > 0:
                st.warning(f"⚠️ 판매준수가 **{G_MIN_P:,}원** 감지됨: 할인 경쟁 대신 세트 구성·콘텐츠로 차별화하세요.")
            if G_FACTS.get("bundle_unverified"):
                st.warning("⚠️ 메모에 `합배송 미확인` 표시가 있습니다. 도매처 장바구니에서 배송비 1회 부과 여부를 먼저 확인하세요.")

            gs_c1, gs_c2 = st.columns([1.1, 1.2], gap="large")
            with gs_c1:
                gs_name = st.text_input("판독할 후보 상품명", value=G_NAME, key=_gk("gs_name"))
                gs_margin_default = max(500, min(20000, int(round(max(g_est_net, 500) / 500.0) * 500)))
                gs_margin = st.slider(
                    "1️⃣ 예상 개당 순마진액 (배송비·수수료 제외 순수익, 원)",
                    500, 20000, gs_margin_default, step=500, key=_gk("gs_margin"),
                )
                if g_est_net < 500 or g_est_net > 20000:
                    st.caption(f"ℹ️ 실제 시트 추정 순마진({g_est_net:,}원)이 슬라이더 범위(500~20,000원) 밖이어서 경계값으로 맞춰졌습니다.")

                gs_blog_idx = 0 if ("식품" in G_CAT or "캠핑" in G_CAT or G_BUNDLE in ("combo", "double")) else 1
                gs_blog_fit = st.selectbox(
                    "2️⃣ 블로그·카페 내돈내산/정보성 홍보 적합도",
                    [
                        "상 (고민 해결형·비교 포인트 명확·선물/시즌 수요 높음) - 25점",
                        "중 (무난한 생필품·후기 작성 가능) - 15점",
                        "하 (단순 소모품·특징이 없어 글 쓰기 막막함) - 5점",
                    ],
                    index=gs_blog_idx,
                    key=_gk("gs_blog_fit"),
                )
                gs_comp = st.selectbox(
                    "3️⃣ 네이버 쇼핑 상위페이지 경쟁 강도",
                    [
                        "블루오션 (상위권에 리뷰 50개 미만 스토어가 3개 이상 보임) - 20점",
                        "보통 (리뷰 100~300개 수준, 블로그 직접 유입으로 승부 가능) - 12점",
                        "레드오션 (상위 10개 모두 리뷰 2,000개 이상 브랜드 독점) - 3점",
                    ],
                    index=1,
                    key=_gk("gs_comp"),
                )
                gs_claim_idx = 1 if ("소형가전" in G_CAT or "식품" in G_CAT) else 0
                gs_claim = st.selectbox(
                    "4️⃣ 파손·사이즈 반품·KC인증·표시법 리스크",
                    [
                        "안전 (파손 위험 낮고 인증 비대상/단순 잡화) - 15점",
                        "보통 (인증 번호 또는 식품고시/소비기한 확인 완료) - 10점",
                        "위험 (유리/액체 파손 위험 높음, 사이즈 반품 다발 의류/신발) - 2점",
                    ],
                    index=gs_claim_idx,
                    key=_gk("gs_claim"),
                )
                gs_upsell_idx = 0 if G_BUNDLE in ("combo", "double") or "식품" in G_CAT else 1
                gs_upsell = st.selectbox(
                    "5️⃣ 2세트 묶음 판매 또는 추가상품 구성 가능 여부",
                    [
                        "가능 (2세트 구매나 전용 케이스/소모품 묶음 판매 적합) - 15점",
                        "단품 위주 (보통 1인당 1개만 구매하는 품목) - 8점",
                    ],
                    index=gs_upsell_idx,
                    key=_gk("gs_upsell"),
                )

            score_m = 25 if gs_margin >= 6000 else (18 if gs_margin >= 4000 else (10 if gs_margin >= 2500 else 3))
            score_b = 25 if "25점" in gs_blog_fit else (15 if "15점" in gs_blog_fit else 5)
            score_c = 20 if "20점" in gs_comp else (12 if "12점" in gs_comp else 3)
            score_r = 15 if "15점" in gs_claim else (10 if "10점" in gs_claim else 2)
            score_u = 15 if "15점" in gs_upsell else 8
            total_gs_score = score_m + score_b + score_c + score_r + score_u

            with gs_c2:
                st.markdown(f"#### 📊 [{gs_name}] 소싱 적합도 종합 판정")
                st.progress(total_gs_score / 100.0, text=f"종합 점수: {total_gs_score}점 / 100점")

                if g_est_net <= 0:
                    st.error(f"🔴 **[마진 주의]** 현재 시트 기준 추정 순마진이 `{g_est_net:,}원`입니다. 판매가·원가·배송비를 먼저 재점검하세요.")
                elif total_gs_score >= 78:
                    st.success(f"🟢 **[즉시 소싱 GO! — {total_gs_score}점 / S급 후보 아이템]**\n\n- 수익성, 블로그 홍보 궁합, 경쟁 강도 모두 양호한 편입니다. 인증·준수가·이미지 사용 허용 여부 확인 후 등록하세요.")
                elif total_gs_score >= 55:
                    st.warning(f"🟡 **[조건부 테스트 소싱 — {total_gs_score}점 / A~B급 아이템]**\n\n- 유료 광고보다 **블로그/카페 무료 유입 전용**으로 가볍게 등록해 테스트해 보세요.")
                else:
                    st.error(f"🔴 **[소싱 패스 권장 (STOP!) — {total_gs_score}점 / 시간 낭비 위험]**\n\n- 마진이 적거나 반품/경쟁 리스크가 큽니다. 과감히 패스하세요!")

                st.dataframe(
                    pd.DataFrame([
                        {"평가 항목": "1. 개당 순마진 점수 (25점 만점)", "획득 점수": f"{score_m}점"},
                        {"평가 항목": "2. 블로그/카페 홍보 적합도 (25점 만점)", "획득 점수": f"{score_b}점"},
                        {"평가 항목": "3. 네이버 쇼핑 경쟁 우위 (20점 만점)", "획득 점수": f"{score_c}점"},
                        {"평가 항목": "4. 반품/인증/표시 안전성 (15점 만점)", "획득 점수": f"{score_r}점"},
                        {"평가 항목": "5. 세트/추가상품 확장성 (15점 만점)", "획득 점수": f"{score_u}점"},
                    ]),
                    use_container_width=True, hide_index=True
                )

        with sub_s3:
            st.subheader("🛡️ 소싱 전 필수! KC인증·전파인증·식약처 대상 품목 자동 판독기")
            st.caption(f"🔄 사이드바 선택 상품 자동 입력: **`{G_NAME}`** (분류: `{G_CAT}`)")
            kc_input = st.text_input(
                "🔍 소싱하려는 상품명 또는 품목 키워드를 입력하세요",
                value=G_NAME,
                key=_gk("kc_input"),
            )

            food_kws = ["오일", "올리브", "아보카도", "아보오일", "런천미트", "통조림", "햄", "참치", "라면", "만두", "식품", "과일", "홍삼", "커피", "차", "음료", "과자", "소스", "김", "쌀"]
            food_hits = [fk for fk in food_kws if fk in kc_input.lower()]
            if food_hits:
                st.warning(
                    f"🥫 **[일반식품·가공식품 표시·광고 점검 대상]** (감지 단어: `{', '.join(food_hits)}`)\n\n"
                    "- **필수 확인:** 식품유형·품목보고번호·원재료명/함량·영양성분·알레르기 유발물질·소비기한·보관방법·1399 신고 안내를 상세페이지와 고시에 직접 기재하세요. (8·9번 탭 참고)\n"
                    "- **표시광고 주의:** 일반식품 문구에 질병·건강기능성 표현(`혈관`, `콜레스테롤`, `다이어트`, `면역력` 등)을 쓰지 마세요.\n"
                    "- **권리 확인:** 실존 브랜드 상품은 온라인 판매 및 상세 이미지 사용 허용 여부를 도매처에 먼저 확인하세요."
                )

            matched_rules = []
            for rule in KC_CERT_RULES:
                hit_kws = [kw for kw in rule["keywords"] if kw in kc_input.lower()]
                if hit_kws:
                    matched_rules.append((rule, hit_kws))

            if matched_rules:
                for rule, hits in matched_rules:
                    if "🔴" in rule["risk_level"]:
                        st.error(f"**{rule['risk_level']} | {rule['category']}** (감지 단어: `{', '.join(hits)}`)\n\n- **필수 확인 인증:** `{rule['cert_name']}`\n- **소싱 체크리스트:**\n{rule['check_point']}")
                    elif "🟠" in rule["risk_level"]:
                        st.warning(f"**{rule['risk_level']} | {rule['category']}** (감지 단어: `{', '.join(hits)}`)\n\n- **필수 확인 인증:** `{rule['cert_name']}`\n- **소싱 체크리스트:**\n{rule['check_point']}")
                    else:
                        st.success(f"**{rule['risk_level']} | {rule['category']}** (감지 단어: `{', '.join(hits)}`)\n\n- **인증 안내:** `{rule['cert_name']}`\n- **소싱 체크리스트:**\n{rule['check_point']}")
            elif not food_hits:
                st.info("🟢 특별 위험 키워드가 감지되지 않았습니다. 아래 5대 카테고리별 필수 인증 기준표를 참고해 안전하게 소싱하세요. (일반식품은 8·9번 탭의 식품고시 체크리스트 필수)")

            st.dataframe(
                pd.DataFrame([{
                    "위험도": r["risk_level"], "품목 카테고리": r["category"],
                    "필수 인증 명칭": r["cert_name"], "주요 해당 키워드": ", ".join(r["keywords"][:8]),
                } for r in KC_CERT_RULES]),
                use_container_width=True, hide_index=True
            )

        with sub_s4:
            st.subheader("📦 위탁판매 효자 상품 ➡️ '소량 사입(도매꾹·1688)' 전환 시점 손익분기(ROI) 판독기")
            st.caption(f"🔄 사이드바 선택 상품 연동: **`{G_NAME}`** · 수수료 {DEFAULT_FEE_RATE}% 기준 (유입 경로·매출 등급에 따라 변동 가능, 직접 발송 시 택배비 별도 고려)")
            roi_c1, roi_c2, roi_c3 = st.columns(3)
            with roi_c1:
                cur_sell_p = st.number_input("현재 스토어 판매가 (원)", value=max(0, int(G_S_PRICE)), step=500, min_value=0, key=_gk("roi_sell_p"))
                cur_drop_cost = st.number_input("현재 1개당 위탁 도매원가 (원)", value=max(0, int(G_W_PRICE)), step=500, min_value=0, key=_gk("roi_drop_c"))
            with roi_c2:
                def_bulk_c = max(0, int(round(G_W_PRICE * 0.65 / 100) * 100)) if G_W_PRICE > 0 else 7500
                bulk_unit_cost = st.number_input("소량 사입 시 1개당 공급단가 (원)", value=def_bulk_c, step=500, min_value=0, key=_gk("roi_bulk_c"))
                bulk_moq = st.number_input("사입 최소 주문 수량 (MOQ, 개)", value=50, step=10, min_value=1, key=_gk("roi_moq"))
            with roi_c3:
                extra_pack_cost = st.number_input("직접 발송 시 개당 부자재·포장비 (원)", value=400, step=100, min_value=0, key=_gk("roi_pack"))
                def_monthly_q = max(1, int(G_QTY)) if (G_HAS_PROD and G_QTY > 0) else 25
                est_monthly_sales = st.number_input("현재 월평균 판매 수량 (개)", value=def_monthly_q, step=5, min_value=1, key=_gk("roi_qty"))

            naver_f = int(round(cur_sell_p * (DEFAULT_FEE_RATE / 100)))
            drop_unit_profit = cur_sell_p - cur_drop_cost - naver_f
            bulk_unit_profit = cur_sell_p - bulk_unit_cost - extra_pack_cost - naver_f

            total_bulk_invest = bulk_unit_cost * bulk_moq
            net_revenue_per_unit = cur_sell_p - extra_pack_cost - naver_f
            bep_units = int((total_bulk_invest // net_revenue_per_unit) + 1) if net_revenue_per_unit > 0 else 999

            monthly_drop_total = drop_unit_profit * est_monthly_sales
            monthly_bulk_total = bulk_unit_profit * est_monthly_sales
            monthly_gain = monthly_bulk_total - monthly_drop_total

            r_col1, r_col2, r_col3 = st.columns(3)
            r_col1.info(f"📊 **개당 순수익 비교 (배송비 제외 기준)**\n\n- 위탁 유지 시: 개당 **{drop_unit_profit:,}원**\n- 사입 전환 시: 개당 **{bulk_unit_profit:,}원** (**{bulk_unit_profit - drop_unit_profit:+,}원**)")
            r_col2.warning(f"⚖️ **사입 투자금 & 원금 회수 손익분기점**\n\n- 초기 사입 투자금({bulk_moq}개): **{total_bulk_invest:,}원**\n- 약 **{bep_units}개** 판매 시 투자 원금 회수")
            r_col3.success(f"💰 **월 {est_monthly_sales}개 판매 시 추가 수익**\n\n- 위탁 월 순수익: {monthly_drop_total:,}원\n- 사입 월 순수익: **{monthly_bulk_total:,}원** (매월 **{monthly_gain:+,}원**)")

        with sub_s5:
            st.subheader("🤝 동일 도매처(출고지) '합배송 꿀조합' 발굴 & 연쇄 구매(Cross-Selling) 마진 계산기")
            st.caption(f"※ 무료배송 1회 부과 가정 · 수수료 {DEFAULT_FEE_RATE}% 기준 (무게·부피가 큰 상품은 장바구니에서 실제 합배송 여부 확인 필요)")
            if G_HAS_PROD:
                st.info(f"📌 현재 선택 상품 `{G_NAME}`의 등록 도매처는 **`{G_VENDOR}`**입니다. 아래 표에서 같은 도매처 묶음 후보를 확인하세요.")
            vendor_groups = {}
            for idx, r in df.iterrows():
                vn = str(r.get("도매처명", "기타")).strip() or "기타"
                vendor_groups.setdefault(vn, []).append(r)

            bundle_match_rows = []
            for vn, items in vendor_groups.items():
                if len(items) >= 2:
                    p1, p2 = items[0], items[1]
                    w1, s1 = int(p1.get("도매원가_num", 0)), int(p1.get("판매가_num", 0))
                    w2, s2 = int(p2.get("도매원가_num", 0)), int(p2.get("판매가_num", 0))
                    ship_cost = int(p1.get("배송비_num", 3000))
                    comb_sales = s1 + s2 - 1000
                    comb_fee = int(round(comb_sales * (DEFAULT_FEE_RATE / 100)))
                    comb_net = comb_sales - (w1 + w2) - ship_cost - comb_fee
                    bundle_match_rows.append({
                        "동일 도매처명": vn,
                        "등록 상품 수": f"{len(items)}종 (합배송 후보)",
                        "추천 메인 상품 (A)": str(p1.get("상품명", "")),
                        "추천 연관 묶음상품 (B)": str(p2.get("상품명", "")),
                        "합배송 절약 택배비(1회)": f"+{ship_cost:,}원 세이브(가정)",
                        "A+B 동시결제 시 순수익": f"{comb_net:,}원 (1,000원 할인·배송비 {ship_cost:,}원 1회 차감)",
                    })
                else:
                    p1 = items[0]
                    bundle_match_rows.append({
                        "동일 도매처명": vn,
                        "등록 상품 수": "1종 (단독 상품)",
                        "추천 메인 상품 (A)": str(p1.get("상품명", "")),
                        "추천 연관 묶음상품 (B)": "➕ 이 공급사에서 연관 상품을 1개 더 소싱해 묶어 파세요!",
                        "합배송 절약 택배비(1회)": "추가 소싱 시 1회분 절약 가능",
                        "A+B 동시결제 시 순수익": "-",
                    })

            st.dataframe(pd.DataFrame(bundle_match_rows), use_container_width=True, hide_index=True)

        with sub_s6:
            st.subheader("📋 원산지·제조사 표기 & 법정 필수 '상품정보제공고시' 10초 완성 치트시트")
            st.caption(f"🔄 사이드바 선택 상품 자동 반영: **`{G_NAME}`** · 분류: `{G_CAT}` · 구성: `{G_BUNDLE_LBL}`")
            ch_c1, ch_c2 = st.columns([1.0, 1.3], gap="large")
            with ch_c1:
                def_origin_idx = 1 if G_FACTS.get("origin") == "국내산" else 0
                origin_type = st.radio(
                    "1️⃣ 소싱 상품 원산지/브랜드 유형 선택",
                    [
                        "① 국내 도매처(도매꾹/오너클랜/도매의신) 수입·중국산 OEM 공산품",
                        "② 국내 도매처 국내 제작(Made in Korea) 상품",
                        "③ 내 스토어 자체 브랜드(PB) 포장·브랜딩 상품",
                    ],
                    index=def_origin_idx,
                    key=_gk("origin_type"),
                )
                gosi_cat_options = [
                    "🥫 가공식품 / 선물세트 / 오일·통조림 (런천미트·올리브유·아보카도오일 등)",
                    "⛺ 스포츠용품 / 캠핑용품 / 레저잡화",
                    "🛋️ 가구 / 인테리어 소품 / 수납용품",
                    "⚡ 소형가전 / 디지털 / 계절가전 (손난로·가습기·청소기)",
                    "🍽️ 주방용품 / 식기 / 텀블러",
                    "🏠 생활용품 / 욕실 / 청소 / 기타 잡화",
                ]
                low_gn = f"{G_CAT} {G_NAME}".lower()
                if "식품" in G_CAT:
                    def_gosi_idx = 0
                elif "캠핑" in G_CAT:
                    def_gosi_idx = 1
                elif "인테리어" in G_CAT or "수납" in G_CAT:
                    def_gosi_idx = 2
                elif "소형가전" in G_CAT:
                    def_gosi_idx = 3
                elif any(k in low_gn for k in ["텀블러", "식기", "머그", "냄비", "주방", "도시락"]):
                    def_gosi_idx = 4
                else:
                    def_gosi_idx = 5

                gosi_cat = st.selectbox(
                    "2️⃣ 스마트스토어 '상품정보제공고시' 품목군 선택",
                    gosi_cat_options,
                    index=def_gosi_idx,
                    key=_gk("gosi_cat"),
                )
                my_store_title = st.text_input("내 스토어 상호명 (협력사 표기용)", value="트렌드픽", key="cheat_store_title")
                my_cs_phone = st.text_input("AS 책임자 및 전화번호", value="070-0000-0000 (네이버 톡톡 문의 환영)", key="cheat_cs_phone")
                import_company = st.text_input("도매처/수입사 표기", value=f"{my_store_title} 협력사(상품상세참조)", key="cheat_import_company")

            if "①" in origin_type:
                cheat_text = (
                    f"[{G_SHORT_NAME}]\n"
                    f"• 원산지 선택: 수입산 ➔ 실제 원산지 국가 확인 후 선택 (수입사: {import_company})\n"
                    f"• 제조사 입력: {my_store_title} 협력사 (또는 실제 제조사/상세참조)\n"
                    f"• 브랜드 입력: (권리 확인 전·비브랜드는 비워두기 권장)\n"
                    f"• 모델명 입력: {my_store_title} 기획 모델 (또는 품번 기입)\n"
                    f"• A/S 책임자와 전화번호: {my_store_title} 고객센터 / {my_cs_phone}"
                )
            elif "②" in origin_type:
                cheat_text = (
                    f"[{G_SHORT_NAME}]\n"
                    f"• 원산지 선택: 국내산 (상세지역 모를 시 '상세설명에 표시' 체크)\n"
                    f"• 제조사 입력: {import_company}\n"
                    f"• 브랜드 입력: (실존 브랜드는 온라인 판매 허용 확인 후 입력)\n"
                    f"• A/S 책임자와 전화번호: {my_store_title} 고객센터 / {my_cs_phone}"
                )
            else:
                cheat_text = (
                    f"[{G_SHORT_NAME}]\n"
                    f"• 원산지 선택: 수입산(실제 제조국) 또는 국내산 정확히 선택\n"
                    f"• 제조사 입력: {my_store_title} OEM 협력공장\n"
                    f"• 브랜드 입력: {my_store_title}\n"
                    f"• A/S 책임자와 전화번호: {my_store_title} 공식 고객센터 / {my_cs_phone}"
                )

            vol_hint = G_FACTS.get("volume") or "(도매처 표기 용량·수량 기입)"
            shelf_hint = G_FACTS.get("shelf_life") or "(입고분 기준 소비기한/제조일 기입)"
            if "🥫" in gosi_cat:
                if G_BUNDLE == "combo":
                    gosi_template = (
                        f"[{G_NAME} — 조합 세트 분리 상품정보제공고시 템플릿]\n"
                        f"※ 서로 다른 2종 조합 세트는 정보를 섞지 말고 [구성 1] / [구성 2]로 각각 분리해 입력합니다.\n\n"
                        f"=== [구성 1] 제품명 기입 ===\n"
                        f"• 식품의 유형 / 품목보고번호: (도매처 라벨 그대로 기입)\n"
                        f"• 생산자 및 소재지(수입원 포함): {import_company}\n"
                        f"• 소비기한(유통기한): {shelf_hint}\n"
                        f"• 내용량 / 수량: (구성 1 용량·수량 기입)\n"
                        f"• 원재료명 및 함량 (원산지 포함): (라벨 원문 기입)\n"
                        f"• 영양성분 / 알레르기 유발물질: (라벨 원문 기입)\n"
                        f"• 보관방법: (실온/냉장·직사광선 회피 등)\n\n"
                        f"=== [구성 2] 제품명 기입 ===\n"
                        f"• 식품의 유형 / 품목보고번호: (도매처 라벨 그대로 기입)\n"
                        f"• 생산자 및 소재지(수입원 포함): {import_company}\n"
                        f"• 소비기한(유통기한): (입고분 기준 기입)\n"
                        f"• 내용량 / 수량: (구성 2 용량·수량 기입)\n"
                        f"• 원재료명 및 함량 (원산지 포함): (라벨 원문 기입)\n"
                        f"• 영양성분 / 알레르기 유발물질: (라벨 원문 기입)\n"
                        f"• 보관방법: (실온/냉장·직사광선 회피 등)\n\n"
                        f"• 출고 형태 안내: 합포장 또는 개별 박스 분리 출고 여부 명시\n"
                        f"• 소비자안전을 위한 주의사항: 부정·불량식품 신고는 국번없이 1399\n"
                        f"• 소비자상담 관련 전화번호: {my_store_title} 고객센터 ({my_cs_phone})"
                    )
                else:
                    double_note = "\n※ 동일 제품 2세트 구성이라면 내용량·수량을 단품 × 2배 총량으로 표기하세요." if G_BUNDLE == "double" else ""
                    gosi_template = (
                        f"[{G_NAME} — 가공식품 상품정보제공고시 필수 입력 체크리스트]\n"
                        f"※ 식품은 '상품상세참조'만 적으면 누락 위험이 있으니 도매처 라벨표를 보고 직접 옮겨 적으세요.{double_note}\n"
                        f"• 제품명 / 식품의 유형: (예: 프레스햄 / 압착올리브유 / 아보카도유)\n"
                        f"• 생산자 및 소재지(수입식품은 수입원 포함): {import_company}\n"
                        f"• 제조연월일, 소비기한(유통기한) 또는 품질유지기한: {shelf_hint}\n"
                        f"• 포장단위별 내용물의 용량(중량), 수량: {vol_hint}\n"
                        f"• 원재료명 및 함량 (원산지 포함): (도매처 성분표 그대로 기입)\n"
                        f"• 영양성분: (열량·나트륨·탄수화물·지방 등 도매처 표기 그대로 기입)\n"
                        f"• 알레르기 유발물질: (돼지고기·닭고기·대두·밀 등 해당 시 필수 표기)\n"
                        f"• 유전자변형식품 해당 여부 / 보관방법: (해당 여부 및 실온·직사광선 회피 등 기입)\n"
                        f"• 소비자안전을 위한 주의사항: 부정·불량식품 신고는 국번없이 1399\n"
                        f"• 소비자상담 관련 전화번호: {my_store_title} 고객센터 ({my_cs_phone})"
                    )
            else:
                gosi_template = (
                    f"[{G_NAME} — {gosi_cat} 표준 입력값]\n"
                    f"• 품명 및 모델명: {G_SHORT_NAME} (상세참조)\n"
                    f"• KC 인증정보: 상품상세참조 (인증 대상 품목은 인증번호 필히 확인)\n"
                    f"• 크기, 중량 / 색상 / 재질: 상품상세참조\n"
                    f"• 제품 구성 (구성품): 본품 (상세페이지 구성품 참조)\n"
                    f"• 동일모델의 출시년월: 상품상세참조 (최근 입고/제조 기준)\n"
                    f"• 제조자(수입자): {import_company}\n"
                    f"• 제조국: 실제 제조국 확인 기입\n"
                    f"• 상품별 세부 사양 및 취급시 주의사항: 상품상세참조\n"
                    f"• 품질보증기준: 관련 법 및 소비자분쟁해결기준에 따름\n"
                    f"• A/S 책임자와 전화번호: {my_store_title} 고객센터 ({my_cs_phone})"
                )

            with ch_c2:
                render_copy_box("📋 1. 스마트스토어 상단 [주요정보·원산지·제조사] 표준 세트", cheat_text, "cheat_origin", "#1e3a8a", 200)
                render_copy_box("📑 2. 스마트스토어 하단 [상품정보제공고시] 품목별 입력값", gosi_template, "cheat_gosi", "#03c75a", 340 if G_BUNDLE == "combo" else 300)
                saved_gosi = st.session_state.get("mk1_drafts", {}).get(G_SIG, {}).get("gosi_text", "")
                if saved_gosi:
                    render_copy_box("📸 3. [4번 메뉴 1번 탭 사진 추출본] 자동 불러온 고시/라벨 정보", saved_gosi, "cheat_saved_gosi", "#6d28d9", 260)
                if "🥫" in gosi_cat:
                    st.warning("⚠️ 일반식품 홍보 시 `혈관`, `콜레스테롤`, `다이어트`, `면역력` 등 건강기능식품 오인 표현을 쓰면 식품표시광고법 위반 소지가 있습니다. 맛·향·요리 활용·선물 구성 위주로 작성하세요.")

        with sub_reg:
            try:
                from register_guide import render_smartstore_guide
                render_smartstore_guide(
                    g_sig=G_SIG,
                    g_name=G_NAME,
                    g_short_name=G_SHORT_NAME,
                    g_vendor=G_VENDOR,
                    g_w_price=G_W_PRICE,
                    g_s_price=G_S_PRICE,
                    g_ship=G_SHIP,
                    g_min_p=G_MIN_P,
                    g_cat=G_CAT,
                    g_bundle=G_BUNDLE,
                    g_facts=G_FACTS,
                    g_cutoff=G_CUTOFF,
                    g_w_url=G_W_URL,
                    g_extra_urls=G_EXTRA_URLS,
                    g_s_url=G_S_URL,
                    g_memo=G_MEMO,
                    default_fee_rate=DEFAULT_FEE_RATE,
                    sheet_base_url=SHEET_BASE_URL,
                )
            except Exception as ex_reg:
                st.error(f"register_guide.py 연동 오류: {ex_reg} (저장소 최상위 폴더에 register_guide.py 파일이 있는지 확인하세요.)")
                   # ==================================================================================
    # MENU 2: 🚨 품절·특가찬스·성적표·좀비진단
    # ==================================================================================
    elif main_menu == "🚨 2. 품절·특가찬스·성적표·좀비진단":
        sub_m1, sub_m2, sub_m3, sub_m4, sub_m5 = st.tabs([
            "🔍 1. 품절·가격인상·🔵도매가인하(특가찬스) 스캔",
            "📝 2. 블로그·카페 죽은 홍보링크 역추적",
            "⚔️ 3. 경쟁사 스토어 최저가 비교·감시",
            "🏆 4. 도매처(공급사)별 수익성·안정성 성적표",
            "🧟 5. 좀비 상품(판매부진·적자) 자동 진단 & 처방전",
        ])

        with sub_m1:
            st.subheader("🔍 등록 상품 품절·단종 · 기습 가격인상 · 🔵도매가 인하(특가 찬스) 양방향 스캔")
            if G_HAS_PROD:
                st.caption(f"📌 현재 작업 상품: **`{G_NAME}`** (아래 버튼으로 시트 전체 상품과 메모 내 보조링크까지 함께 점검합니다.)")
            scan_free_ship = st.checkbox(
                f"무료배송 기준 순마진 계산 (시트의 배송비 차감 · 수수료 {DEFAULT_FEE_RATE}% 적용)",
                value=True, key="scan_free_ship"
            )
            if st.button("🚀 전체 상품 도매처 품절 & 가격 변동(인상/인하) 실시간 스캔 실행", type="primary", use_container_width=True):
                results, dead_blog_posts = [], []
                progress_bar = st.progress(0, text="도매처 링크(메모 내 보조링크 포함) 및 가격 변동을 점검하고 있습니다...")
                total_items = len(df)

                for idx, row in df.iterrows():
                    p_name = str(row.get("상품명", f"상품 {idx+1}"))
                    w_name = str(row.get("도매처명", "-"))
                    w_url = "" if pd.isna(row.get("도매처링크")) else str(row.get("도매처링크", "")).strip()
                    s_url = "" if pd.isna(row.get("스마트스토어링크")) else str(row.get("스마트스토어링크", "")).strip()
                    b_url = "" if pd.isna(row.get("블로그홍보링크")) else str(row.get("블로그홍보링크", "")).strip()
                    w_price = int(row.get("도매원가_num", 0))
                    s_price = int(row.get("판매가_num", 0))
                    ship_p = int(row.get("배송비_num", 0))
                    memo_txt = str(row.get("메모_str", ""))
                    min_p = extract_min_price_warning(memo_txt)

                    est_fee = int(round(s_price * (DEFAULT_FEE_RATE / 100)))
                    eff_ship = ship_p if scan_free_ship else 0
                    unit_net = s_price - w_price - eff_ship - est_fee
                    unit_margin_pct = (unit_net / s_price * 100) if s_price > 0 else 0.0

                    status_badge, detail_msg = check_wholesale_status(
                        w_url, w_price, s_price, DEFAULT_FEE_RATE, ship_p, scan_free_ship
                    )

                    # 조합세트 등 메모 칸에 적힌 보조 도매처 링크도 함께 스캔
                    extra_urls = extract_extra_urls(memo_txt, w_url)
                    for ex_idx, ex_u in enumerate(extra_urls):
                        ex_badge, ex_msg = check_wholesale_status(ex_u, 0, 0, DEFAULT_FEE_RATE, 0, False)
                        detail_msg += f" | [보조링크{ex_idx+1}: {ex_badge} - {ex_msg}]"
                        if "🔴" in ex_badge and "🔴" not in status_badge:
                            status_badge = ex_badge
                        elif "🟡" in ex_badge and "🟢" in status_badge:
                            status_badge = "🟡 보조링크 수동확인"

                    results.append({
                        "No": idx + 1, "상태": status_badge, "상품명": p_name, "도매처": w_name,
                        "시트도매원가": f"{w_price:,}원", "스토어판매가": f"{s_price:,}원",
                        "배송비": f"{ship_p:,}원",
                        "준수가": f"{min_p:,}원" if min_p > 0 else "-",
                        "개당순마진": f"{unit_net:,}원 ({unit_margin_pct:.1f}%)",
                        "점검 결과 상세": detail_msg,
                        "도매처 링크": w_url if w_url.startswith("http") else "",
                        "내 스토어": s_url if s_url.startswith("http") else "",
                        "블로그/카페": b_url if b_url.startswith("http") else "",
                    })
                    if "🔴" in status_badge or "🟠" in status_badge:
                        dead_blog_posts.append({
                            "위험 상태": status_badge, "문제가 발생한 상품명": p_name, "점검 내용": detail_msg,
                            "수정해야 할 블로그/카페 게시글": b_url if b_url.startswith("http") else "",
                            "내 스마트스토어 링크": s_url if s_url.startswith("http") else "",
                        })
                    progress_bar.progress((idx + 1) / total_items, text=f"[{idx+1}/{total_items}] {p_name} 점검 완료")

                st.session_state["last_scan_results"] = results
                st.session_state["dead_blog_posts"] = dead_blog_posts

            if "last_scan_results" in st.session_state:
                results = st.session_state["last_scan_results"]
                if G_HAS_PROD:
                    sel_hit = [r for r in results if r["상품명"] == G_NAME]
                    if sel_hit:
                        sr = sel_hit[0]
                        st.info(f"📌 선택 상품 `{G_NAME}` 최근 점검 결과: **{sr['상태']}** — {sr['점검 결과 상세']}")

                m1, m2, m3, m4, m5 = st.columns(5)
                m1.metric("🟢 정상 판매 가능", f"{sum(1 for r in results if '🟢' in r['상태'])}건")
                m2.metric("🔴 품절/단종 위험", f"{sum(1 for r in results if '🔴' in r['상태'])}건")
                m3.metric("🟠 원가인상/저마진 주의", f"{sum(1 for r in results if '🟠' in r['상태'])}건")
                m4.metric("🔵 도매가 인하(특가찬스)", f"{sum(1 for r in results if '🔵' in r['상태'])}건")
                m5.metric("🟡 수동 확인 필요", f"{sum(1 for r in results if '🟡' in r['상태'])}건")

                st.dataframe(
                    pd.DataFrame(results), use_container_width=True, hide_index=True,
                    column_config={
                        "도매처 링크": st.column_config.LinkColumn("도매처", display_text="🔗 도매처 열기"),
                        "내 스토어": st.column_config.LinkColumn("스마트스토어", display_text="🏪 스토어 열기"),
                        "블로그/카페": st.column_config.LinkColumn("홍보글", display_text="📝 홍보글 열기"),
                    },
                )

        with sub_m2:
            st.subheader("📝 블로그·카페 홍보글 '죽은 링크 / 품절 상품' 역추적기")
            if "dead_blog_posts" in st.session_state and st.session_state["dead_blog_posts"]:
                st.error("🚨 **최근 품절/가격인상 스캔에서 감지된 '즉시 링크 교체 필요' 블로그·카페 게시글 목록입니다!**")
                st.dataframe(
                    pd.DataFrame(st.session_state["dead_blog_posts"]),
                    use_container_width=True, hide_index=True,
                    column_config={
                        "수정해야 할 블로그/카페 게시글": st.column_config.LinkColumn("홍보글", display_text="📝 열기"),
                        "내 스마트스토어 링크": st.column_config.LinkColumn("스토어", display_text="🏪 열기"),
                    },
                )

            blog_audit_rows = []
            for idx, row in df.iterrows():
                p_name = str(row.get("상품명", f"상품 {idx+1}"))
                b_url = "" if pd.isna(row.get("블로그홍보링크")) else str(row.get("블로그홍보링크", "")).strip()
                s_url = "" if pd.isna(row.get("스마트스토어링크")) else str(row.get("스마트스토어링크", "")).strip()
                w_url = "" if pd.isna(row.get("도매처링크")) else str(row.get("도매처링크", "")).strip()
                post_status = "⚪ 홍보글 미등록" if not b_url or b_url in ("https://blog.naver.com/", "https://cafe.naver.com/") else "🟢 홍보링크 연결됨"
                mark = "⭐ " if (G_HAS_PROD and p_name == G_NAME) else ""
                blog_audit_rows.append({
                    "No": idx + 1, "상품명": f"{mark}{p_name}", "홍보글 상태": post_status,
                    "블로그/카페 게시글 바로가기": b_url if b_url.startswith("http") else "",
                    "연결된 스마트스토어": s_url if s_url.startswith("http") else "",
                    "원본 도매처": w_url if w_url.startswith("http") else "",
                })
            st.dataframe(
                pd.DataFrame(blog_audit_rows),
                use_container_width=True, hide_index=True,
                column_config={
                    "블로그/카페 게시글 바로가기": st.column_config.LinkColumn("홍보글", display_text="📝 열기"),
                    "연결된 스마트스토어": st.column_config.LinkColumn("스마트스토어", display_text="🏪 열기"),
                    "원본 도매처": st.column_config.LinkColumn("도매처", display_text="🔗 열기"),
                },
            )

        with sub_m3:
            st.subheader("⚔️ 경쟁사(타 판매자) 최저가 비교 & 마진 방어 시뮬레이터")
            st.caption(f"🔄 사이드바 선택 상품 자동 연동: **`{G_NAME}`** · 수수료 {DEFAULT_FEE_RATE}% 가정 (유입 경로·매출 등급에 따라 변동 가능)")

            if G_MIN_P > 0:
                st.warning(f"⚠️ 이 상품의 판매준수가는 **{G_MIN_P:,}원**입니다. 가격 인하·쿠폰 적용 시 준수가 미만으로 내리지 마세요.")

            cc1, cc2, cc3 = st.columns(3)
            with cc1:
                my_curr_price = st.number_input("내 스토어 현재 판매가 (원)", value=max(0, int(G_S_PRICE)), step=500, min_value=0, key=_gk("comp_my_s"))
                my_curr_w = st.number_input("내 도매 공급원가 (원)", value=max(0, int(G_W_PRICE)), step=500, min_value=0, key=_gk("comp_my_w"))
                my_curr_ship = st.number_input("무료배송 시 차감 배송비 (원)", value=max(0, int(G_SHIP)), step=100, min_value=0, key=_gk("comp_my_ship"))
            with cc2:
                comp_manual_price = st.number_input(
                    "경쟁사 실결제가 입력 (배송비 포함 권장, 원)",
                    value=max(G_S_PRICE - 1000, 0), step=500, min_value=0, key=_gk("comp_other_p"),
                )
                comp_url_input = st.text_input("경쟁사 상품 URL (선택 - 스캔 테스트용)", placeholder="https://...", key=_gk("comp_url"))
            with cc3:
                match_price = max(comp_manual_price - 100, 0)
                fee_at_match = int(round(match_price * (DEFAULT_FEE_RATE / 100)))
                profit_at_match = match_price - my_curr_w - my_curr_ship - fee_at_match
                margin_at_match = (profit_at_match / match_price * 100) if match_price > 0 else 0.0
                if G_MIN_P > 0 and match_price < G_MIN_P:
                    st.error(f"🛑 **판매준수가 위반 위험!** 대응가({match_price:,}원)가 준수가({G_MIN_P:,}원)보다 낮습니다. 가격 대신 세트 구성·인포그래픽으로 승부하세요!")
                elif profit_at_match > 2000:
                    st.success(f"💡 **최저가 방어 가능! ({match_price:,}원 세팅 시)**\n\n개당 **{profit_at_match:,}원 (마진 {margin_at_match:.1f}%)** 남음!")
                else:
                    st.error(f"🚨 **출혈 경쟁 주의! ({match_price:,}원 세팅 시)**\n\n순수익 **{profit_at_match:,}원 ({margin_at_match:.1f}%)**. 가격 대신 인포그래픽/사은품으로 승부하세요!")

            if comp_url_input and st.button("🔍 경쟁사 URL 가격 자동 추출 시도", use_container_width=True, key=_gk("comp_scan_btn")):
                c_badge, c_ext_p, c_msg = scan_competitor_page(comp_url_input, my_curr_price)
                st.info(f"**{c_badge}** | 추출 가격: {c_ext_p:,}원 | {c_msg}")

        with sub_m4:
            st.subheader("🏆 도매처(공급사)별 수익 기여도 & 안정성 성적표")
            st.caption(f"※ 무료배송(시트 배송비 차감) · 수수료 {DEFAULT_FEE_RATE}% 기준 계산")
            if G_HAS_PROD:
                st.info(f"📌 현재 선택 상품 `{G_NAME}`의 도매처: **`{G_VENDOR}`** (아래 표에 ⭐로 표시)")
            vendor_stats = {}
            for idx, row in df.iterrows():
                v_name = str(row.get("도매처명", "기타")).strip() or "기타"
                w_p = int(row.get("도매원가_num", 0))
                s_p = int(row.get("판매가_num", 0))
                ship_p = int(row.get("배송비_num", 0))
                qty = int(row.get("누적판매수량_num", 0))
                ad_c = int(row.get("광고및기타지출_num", 0))
                fee = int(round(s_p * (DEFAULT_FEE_RATE / 100)))
                net_p = (s_p - w_p - ship_p - fee) * qty - ad_c
                rev = s_p * qty

                if v_name not in vendor_stats:
                    vendor_stats[v_name] = {"items": 0, "qty": 0, "rev": 0, "profit": 0}
                vendor_stats[v_name]["items"] += 1
                vendor_stats[v_name]["qty"] += qty
                vendor_stats[v_name]["rev"] += rev
                vendor_stats[v_name]["profit"] += net_p

            vendor_rows = []
            for v_name, st_d in vendor_stats.items():
                avg_roi = (st_d["profit"] / st_d["rev"] * 100) if st_d["rev"] > 0 else 0.0
                if avg_roi >= 30 and st_d["profit"] >= 100000:
                    grade = "👑 S등급 (주력 소싱처)"
                elif avg_roi >= 20:
                    grade = "🟢 A등급 (우수 공급처)"
                elif avg_roi >= 10:
                    grade = "🟡 B등급 (마진 개선 필요)"
                else:
                    grade = "🔴 C등급 (교체 검토)"

                v_mark = "⭐ " if (G_HAS_PROD and v_name == G_VENDOR) else ""
                vendor_rows.append({
                    "도매처명": f"{v_mark}{v_name}", "종합 평가 등급": grade, "등록 상품 수": f"{st_d['items']}종",
                    "총 판매수량": f"{st_d['qty']:,}개", "총 매출액": f"{st_d['rev']:,}원",
                    "누적 순수익 기여": f"{st_d['profit']:,}원", "평균 순마진율": f"{avg_roi:.1f}%",
                })
            st.dataframe(pd.DataFrame(vendor_rows), use_container_width=True, hide_index=True)

        with sub_m5:
            st.subheader("🧟 좀비 상품(판매 부진 · 광고비 적자) 자동 진단 & 리뉴얼 처방전")
            st.caption(f"※ 무료배송(시트 배송비 차감) · 수수료 {DEFAULT_FEE_RATE}% 기준 계산")
            zombie_rows = []
            for idx, row in df.iterrows():
                p_name = str(row.get("상품명", f"상품 {idx+1}"))
                w_p = int(row.get("도매원가_num", 0))
                s_p = int(row.get("판매가_num", 0))
                ship_p = int(row.get("배송비_num", 0))
                qty = int(row.get("누적판매수량_num", 0))
                ad_c = int(row.get("광고및기타지출_num", 0))
                fee = int(round(s_p * (DEFAULT_FEE_RATE / 100)))
                unit_m = s_p - w_p - ship_p - fee
                net_p = (unit_m * qty) - ad_c

                if net_p < 0:
                    z_status = "🔴 적자 좀비 (즉시 수술 필요)"
                    rx = "1) 유료 검색광고 중단 검토 2) 4번 메뉴에서 세부 키워드로 상품명 보완 후 블로그 후기·정보글 유입으로 전환"
                elif qty <= 5:
                    z_status = "🟠 판매 부진 (노출 리뉴얼 요망)"
                    rx = "1) 사진 세탁 + 썸네일 배지 합성 + 4번 메뉴 6번 탭 SEO 상품명·태그 10개 리뉴얼 권장"
                elif unit_m < 3000:
                    z_status = "🟡 박리다매형 (객단가 상승 필요)"
                    rx = "1) 5번 메뉴 '묶음세트 스튜디오'로 본품+사은품 풀패키지 구성 검토"
                else:
                    z_status = "🟢 건강 효자 상품 (유지·확장)"
                    rx = "1) 품절 방어 최우선 2) 1번 메뉴 '소량 사입 전환 판독기'로 사입 전환 시 추가 수익 확인 권장"

                mark = "⭐ " if (G_HAS_PROD and p_name == G_NAME) else ""
                zombie_rows.append({
                    "진단 등급": z_status, "상품명": f"{mark}{p_name}", "누적 판매량": f"{qty}개",
                    "개당 순마진": f"{unit_m:,}원", "누적 순수익": f"{net_p:,}원", "맞춤 리뉴얼 처방전 (Action Plan)": rx,
                })
            st.dataframe(pd.DataFrame(zombie_rows), use_container_width=True, hide_index=True)

    # ==================================================================================
    # MENU 3: 📦 발주·대체발송·반품·리뷰카드
    # ==================================================================================
    elif main_menu == "📦 3. 발주·대체발송·반품·리뷰카드":
        sub_o1, sub_o_plan, sub_o2, sub_o_alt, sub_o_ret, sub_o3, sub_o4, sub_o5, sub_o_card, sub_o6 = st.tabs([
            "📦 1. 주문 ➡️ 발주 변환",
            "⏰ 2. 발주 마감 플래너",
            "🚚 3. 송장 ➡️ 일괄 발송",
            "🔄 4. 품절 시 1:1 대체발송 유도기",
            "🧮 5. 반품 택배비 정산기",
            "🛡️ 6. 진상 고객 DB",
            "💬 7. CS 답변 복사함",
            "⭐ 8. 리뷰 답글 생성기",
            "🎁 9. 톡톡 리뷰카드(PNG)",
            "💌 10. 블로그·카페 댓글 유도",
        ])

        if "blacklist_keywords" not in st.session_state:
            st.session_state["blacklist_keywords"] = "010-0000-0000, 상습파손클레임, 허위반품요구"

        with sub_o1:
            st.subheader("📦 스마트스토어 주문서 ➡️ 도매처 발주 엑셀 변환 (+🏝️제주·도서산간 추가운임 & 진상고객 자동 감지)")
            uploaded_order_file = st.file_uploader(
                "📂 스마트스토어 주문내역 파일 업로드 (.csv 또는 .xlsx 지원 - 미업로드 시 제주도 포함 샘플 3건으로 즉시 테스트)",
                type=["csv", "xlsx"], key="ord_up"
            )

            if uploaded_order_file is not None:
                try:
                    if uploaded_order_file.name.endswith(".csv"):
                        try:
                            raw_orders = pd.read_csv(uploaded_order_file, encoding="utf-8")
                        except UnicodeDecodeError:
                            uploaded_order_file.seek(0)
                            raw_orders = pd.read_csv(uploaded_order_file, encoding="cp949")
                    else:
                        raw_orders = pd.read_excel(uploaded_order_file)
                except Exception as ex_ord:
                    st.error(f"주문 파일을 읽지 못했습니다: {type(ex_ord).__name__} (엑셀 업로드가 안 되면 .csv로 저장해 올려보세요.)")
                    raw_orders = pd.DataFrame()
            else:
                raw_orders = pd.DataFrame([
                    {
                        "상품주문번호": "202611120001", "상품명": "캠핑용 초경량 감성 우드 롤테이블",
                        "옵션정보": "컬러: 내추럴우드", "수량": 1, "수취인명": "김민수",
                        "수취인연락처1": "010-1234-5678", "우편번호": "13529",
                        "배송지": "경기도 성남시 분당구 판교역로 166 101동 202호", "배송메세지": "문 앞에 놓아주세요.",
                    },
                    {
                        "상품주문번호": "202611120002", "상품명": "충전식 손난로 보조배터리 10000mAh",
                        "옵션정보": "컬러: 크림화이트", "수량": 2, "수취인명": "이서연",
                        "수취인연락처1": "010-9876-5432", "우편번호": "06236",
                        "배송지": "서울특별시 강남구 테헤란로 152 3층", "배송메세지": "경비실에 맡겨주세요.",
                    },
                    {
                        "상품주문번호": "202611120003", "상품명": "크리스마스 미니 트리 LED 풀세트",
                        "옵션정보": "기본형 풀세트", "수량": 1, "수취인명": "박제주",
                        "수취인연락처1": "010-5555-7777", "우편번호": "63000",
                        "배송지": "제주특별자치도 제주시 첨단로 242", "배송메세지": "선물용이니 안전배송 부탁드려요.",
                    },
                ])

            if not raw_orders.empty:
                def pick_col(df_in, candidates, default_val=""):
                    for c in candidates:
                        if c in df_in.columns:
                            return df_in[c].fillna(default_val).astype(str)
                    return pd.Series([default_val] * len(df_in))

                sheet_map = {
                    str(s_r.get("상품명", "")).strip(): (
                        str(s_r.get("도매처명", "-")),
                        "" if pd.isna(s_r.get("도매처링크")) else str(s_r.get("도매처링크", "")).strip(),
                        int(s_r.get("도매원가_num", 0)),
                    ) for _, s_r in df.iterrows()
                }
                bl_tokens = [k.strip() for k in st.session_state["blacklist_keywords"].split(",") if k.strip()]

                ord_nos = pick_col(raw_orders, ["상품주문번호", "주문번호"], "0000")
                p_names = pick_col(raw_orders, ["상품명", "주문상품명", "품목명"])
                opts = pick_col(raw_orders, ["옵션정보", "옵션", "선택사항"], "단품")
                qtys = pick_col(raw_orders, ["수량", "주문수량", "구매수량"], "1")
                recs = pick_col(raw_orders, ["수취인명", "받는분", "수령인"])
                phones = pick_col(raw_orders, ["수취인연락처1", "수취인연락처", "전화번호", "핸드폰"])
                zips = pick_col(raw_orders, ["우편번호", "우편번호(5자리)"], "00000")
                addrs = pick_col(raw_orders, ["배송지", "통합배송지", "주소", "수취인주소"])
                memos = pick_col(raw_orders, ["배송메세지", "배송메모", "요청사항"], "안전배송 부탁드립니다.")

                converted_rows = []
                island_alert_cnt = 0
                for i in range(len(raw_orders)):
                    pn = p_names.iloc[i].strip()
                    addr_str = addrs.iloc[i]
                    zip_str = zips.iloc[i].strip()
                    w_vendor, w_link, w_cost = sheet_map.get(pn, ("직접확인", "", 0))
                    row_concat = f"{recs.iloc[i]} {phones.iloc[i]} {addr_str}"

                    risk_flag = "🚨 요주의 고객 확인!" if any(bt in row_concat for bt in bl_tokens) else "🟢 정상"
                    is_island = any(ik in addr_str for ik in ISLAND_KEYWORDS) or zip_str.startswith("63") or zip_str.startswith("402")
                    if is_island:
                        island_alert_cnt += 1
                        ship_zone = "🏝️ 도서산간/제주 (추가운임 3~5천원 확인!)"
                    else:
                        ship_zone = "🚚 일반지역"

                    converted_rows.append({
                        "배송권역(운임경보)": ship_zone,
                        "고객검증": risk_flag, "상품주문번호": ord_nos.iloc[i], "매칭도매처": w_vendor,
                        "받는사람(수취인)": recs.iloc[i], "휴대폰번호": phones.iloc[i], "우편번호": zip_str,
                        "배송지주소": addr_str, "주문상품명": pn, "옵션명": opts.iloc[i],
                        "발주수량": qtys.iloc[i], "배송메모": memos.iloc[i], "도매처상품링크": w_link,
                    })

                if island_alert_cnt > 0:
                    st.warning(
                        f"🏝️ **[제주·도서산간 주문 {island_alert_cnt}건 감지됨!]** "
                        "도매처 발주 시 추가 배송비(통상 3,000~5,000원)가 청구되어 역마진이 날 수 있으니, 고객이 추가배송비를 결제했는지 반드시 확인하세요!"
                    )

                df_conv = pd.DataFrame(converted_rows)
                st.dataframe(
                    df_conv, use_container_width=True, hide_index=True,
                    column_config={"도매처상품링크": st.column_config.LinkColumn("도매처", display_text="🔗 열기")},
                )

                dl_c1, dl_c2 = st.columns(2)
                with dl_c1:
                    dome_csv = df_conv[["받는사람(수취인)", "휴대폰번호", "우편번호", "배송지주소", "주문상품명", "옵션명", "발주수량", "배송메모"]].to_csv(index=False).encode("utf-8-sig")
                    st.download_button("📥 [도매꾹/도매매 규격] 대량 발주서 CSV 다운로드", data=dome_csv, file_name=f"도매매_발주서_{today.strftime('%Y%m%d')}.csv", mime="text/csv", type="primary", use_container_width=True)
                with dl_c2:
                    owner_csv = df_conv[["상품주문번호", "주문상품명", "옵션명", "발주수량", "받는사람(수취인)", "휴대폰번호", "우편번호", "배송지주소", "배송메모"]].to_csv(index=False).encode("utf-8-sig")
                    st.download_button("📥 [오너클랜/일반도매 규격] 발주서 CSV 다운로드", data=owner_csv, file_name=f"오너클랜_발주서_{today.strftime('%Y%m%d')}.csv", mime="text/csv", use_container_width=True)

        with sub_o_plan:
            st.subheader("⏰ 요일·시간대별 도매처 발주 마감 골든타임 플래너")
            weekday_names = ["월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일"]
            curr_wday = weekday_names[today.weekday()]
            curr_hour = now_kst.hour

            st.write(f"현재 시각은 **{curr_wday} {now_kst.strftime('%H시 %M분')}**입니다. 마감 시간이 빠른 공급사부터 순서대로 발주를 넣으세요.")
            if G_HAS_PROD and G_FACTS.get("cutoff"):
                st.info(f"📌 선택 상품 `{G_SHORT_NAME}` 메모 기준 출고 안내: **{G_FACTS['cutoff']}**")
            if today.weekday() == 0:
                st.error("🚨 **[월요일 오전 비상 경보!]** 주말 동안 쌓인 주문이 몰려 품절과 출고 지연이 잦은 요일입니다. 오전 10시 전 발주를 권장합니다.")
            elif today.weekday() == 4:
                st.warning("⚡ **[금요일 오후 발주 주의!]** 오늘 오후 마감 시간을 놓치면 다음 주 월요일로 출고가 밀려 취소율이 높아질 수 있습니다.")

            cutoff_schedule = [
                {"우선순위": "1순위 (오전 마감)", "도매처 / 공급사 유형": "오너클랜 일부 빠른마감 공급사 / 식품·냉동 도매처", "권장 발주 마감": "오전 10:30 이전", "송장 나오는 시간": "오후 3:00 ~ 5:00", "현재 상태": "🟢 발주 가능" if curr_hour < 10 else "🔴 당일출고 마감 임박/종료"},
                {"우선순위": "2순위 (정오 마감)", "도매처 / 공급사 유형": "도매매(도매꾹) 주요 인기 공급사 / 대형 생활용품 총판", "권장 발주 마감": "오후 12:30 이전", "송장 나오는 시간": "오후 4:00 ~ 6:00", "현재 상태": "🟢 발주 가능" if curr_hour < 12 else "🟠 마감 주의 (즉시 발주 요망)"},
                {"우선순위": "3순위 (오후 마감)", "도매처 / 공급사 유형": "오너클랜 일반 공급사 / 자체 물류센터 보유 도매처", "권장 발주 마감": "오후 14:00 이전", "송장 나오는 시간": "오후 5:00 ~ 7:00", "현재 상태": "🟢 여유 있음" if curr_hour < 14 else "🔴 내일 출고로 이월 가능성 높음"},
            ]
            st.dataframe(pd.DataFrame(cutoff_schedule), use_container_width=True, hide_index=True)

        with sub_o2:
            st.subheader("🚚 도매처 출고 송장번호 ➡️ 스마트스토어 일괄 발송처리 엑셀(CSV) 변환기")
            up_inv = st.file_uploader("📂 도매처 송장 파일 업로드 (.csv / .xlsx - 미업로드 시 샘플 데이터로 즉시 테스트)", type=["csv", "xlsx"], key="inv_up")
            if up_inv is not None:
                try:
                    df_inv_raw = pd.read_csv(up_inv) if up_inv.name.endswith(".csv") else pd.read_excel(up_inv)
                except Exception as ex_inv:
                    st.error(f"송장 파일을 읽지 못했습니다: {type(ex_inv).__name__} (.csv 파일 업로드를 권장합니다.)")
                    df_inv_raw = pd.DataFrame()
            else:
                df_inv_raw = pd.DataFrame([
                    {"상품주문번호": "202611120001", "수취인명": "김민수", "택배사": "CJ대한통운", "운송장번호": "6543-1234-9876"},
                    {"상품주문번호": "202611120002", "수취인명": "이서연", "택배사": "한진택배", "운송장번호": "4123-8765-0012"},
                ])

            if not df_inv_raw.empty:
                naver_dispatch_rows = []
                for idx_i, r_i in df_inv_raw.iterrows():
                    ord_no = str(r_i.get("상품주문번호", r_i.get("주문번호", f"20261112000{idx_i+1}")))
                    courier = str(r_i.get("택배사", r_i.get("배송업체", "CJ대한통운")))
                    track_no = re.sub(r"[^0-9]", "", str(r_i.get("운송장번호", r_i.get("송장번호", ""))))
                    naver_dispatch_rows.append({
                        "상품주문번호": ord_no, "배송방법": "택배,등기,소포", "택배사": courier,
                        "송장번호": track_no, "수취인명(확인용)": str(r_i.get("수취인명", r_i.get("받는사람", "-"))),
                    })
                df_dispatch = pd.DataFrame(naver_dispatch_rows)
                st.dataframe(df_dispatch, use_container_width=True, hide_index=True)

                dispatch_csv = df_dispatch[["상품주문번호", "배송방법", "택배사", "송장번호"]].to_csv(index=False).encode("utf-8-sig")
                st.download_button(
                    "🚀 [네이버 스마트스토어 일괄 발송처리용] 송장 파일 다운로드",
                    data=dispatch_csv, file_name=f"스마트스토어_일괄발송_{today.strftime('%Y%m%d')}.csv",
                    mime="text/csv", type="primary", use_container_width=True
                )

        with sub_o_alt:
            st.subheader("🔄 도매처 품절 시 주문 취소 막는 '1:1 대체 상품(윗급/유사모델) 발송 유도' 계산기 & CS 생성기")
            st.caption(f"🔄 사이드바 선택 상품 연동: **`{G_NAME}`** · 수수료 {DEFAULT_FEE_RATE}% 가정 (유입 경로·매출 등급에 따라 변동 가능, 무료배송 시 배송비 별도 고려)")
            alt_c1, alt_c2, alt_c3 = st.columns(3)
            with alt_c1:
                alt_cust = st.text_input("고객명", value="김민수", key=_gk("alt_cust"))
                orig_item_name = st.text_input("품절된 원 주문 상품/옵션명", value=G_NAME, key=_gk("alt_orig_name"))
                orig_sell_price = st.number_input("고객 결제 금액 (원)", value=max(0, int(G_S_PRICE)), step=500, min_value=0, key=_gk("alt_orig_s"))
            with alt_c2:
                orig_w_cost = st.number_input("품절된 기존 도매처 원가 (원)", value=max(0, int(G_W_PRICE)), step=500, min_value=0, key=_gk("alt_orig_w"))
                def_alt_label = f"{G_SHORT_NAME} (유사·상위 구성 모델)"
                alt_item_name = st.text_input("제안할 대체 상품/옵션명", value=def_alt_label, key=_gk("alt_new_name"))
                alt_w_cost = st.number_input("대체 상품 도매처 발주 원가 (원)", value=max(0, int(G_W_PRICE + 2000)), step=500, min_value=0, key=_gk("alt_new_w"))
            with alt_c3:
                est_f = int(round(orig_sell_price * (DEFAULT_FEE_RATE / 100)))
                orig_profit = orig_sell_price - orig_w_cost - est_f
                alt_profit = orig_sell_price - alt_w_cost - est_f
                diff_cost = alt_w_cost - orig_w_cost

                if alt_profit >= 1000:
                    st.success(f"✅ **대체 발송 추천! (취소 페널티 방어)**\n\n- 기존 마진(배송비 제외): {orig_profit:,}원 ➡️ **대체 발송 마진: `{alt_profit:,}원`** (차액 {diff_cost:+,}원)")
                else:
                    st.warning(f"⚠️ **대체 발송 시 마진(배송비 제외): `{alt_profit:,}원`**\n\n- 등급 심사 기간이라 취소 페널티를 피해야 할 때만 신중히 진행하세요.")
                if G_MIN_P > 0:
                    st.caption(f"ℹ️ 대체 상품도 공급사 판매준수가 기준(기존 참고: {G_MIN_P:,}원)에 저촉되지 않는지 확인하세요.")

            alt_cs_msg = (
                f"안녕하세요, {alt_cust} 고객님! 주문해주신 [{orig_item_name}] 출고 전 최종 검수 과정에서 마지막 재고에 아쉬운 부분이 확인되어 연락드렸습니다.\n\n"
                f"하자 있는 상품을 그대로 보내드릴 수 없어 확인해 보니, 해당 구성은 재입고까지 시일이 다소 소요될 예정입니다.\n\n"
                f"만약 고객님께서 괜찮으시다면, 기다리시지 않도록 저희가 판매가 차액을 부담하여 [{alt_item_name}] 새 상품으로 **추가 비용 없이 우선 출고**해 드리고자 합니다!\n\n"
                f"1) [{alt_item_name}]으로 추가 비용 없이 출고\n"
                f"2) 주문 취소 및 전액 환불 진행\n\n"
                f"편하신 번호(1번 또는 2번)로 답장 남겨주시면 고객님 뜻에 맞춰 빠르게 처리해 드리겠습니다. 감사합니다!"
            )
            render_copy_box("💌 고객 수락률 높은 '추가비용 없는 대체 발송 제안' 톡톡/문자 원클릭 복사", alt_cs_msg, "alt_cs_box", "#2563eb", 230)

        with sub_o_ret:
            st.subheader("🧮 반품·교환 발생 시 '도매처 vs 내 스토어' 택배비 손익 정산기")
            st.caption(f"🔄 사이드바 선택 상품 연동: **`{G_NAME}`** · 분류: `{G_CAT}` · 시트 배송비 `{G_SHIP:,}원`")
            if "식품" in G_CAT:
                st.warning("🥫 **식품류 반품 유의:** 식품 특성상 단순변심이라도 **개봉·섭취·포장 훼손**이 있으면 전자상거래법상 반품이 제한될 수 있습니다. 미개봉 회수 가능 여부를 먼저 확인하세요.")
            rt1, rt2, rt3, rt4 = st.columns(4)
            def_ship_val = int(G_SHIP) if G_SHIP > 0 else 3000
            with rt1:
                ret_reason = st.selectbox(
                    "1️⃣ 반품/교환 사유",
                    ["단순변심 (색상·사이즈·기호 불만족 등 고객 귀책)", "상품불량 / 파손 / 오배송 (도매처·판매자 귀책)"],
                    key=_gk("ret_reason"),
                )
            with rt2:
                init_ship_type = st.selectbox(
                    "2️⃣ 내 스토어 초기 배송비 조건",
                    ["무료배송 (내가 초도 배송비 부담했음)", "유료배송 (고객이 결제 시 배송비 냈음)"],
                    key=_gk("ret_init_type"),
                )
            with rt3:
                w_init_ship = st.number_input("3️⃣ 도매처 초도 출고 택배비 (원)", value=def_ship_val, step=500, min_value=0, key=_gk("ret_w_init"))
            with rt4:
                w_ret_ship = st.number_input("4️⃣ 도매처 반품 회수 택배비 (편도, 원)", value=max(def_ship_val, 3000), step=500, min_value=0, key=_gk("ret_w_ret"))

            if "상품불량" in ret_reason:
                charge_to_customer, pay_to_wholesale, my_net_loss = 0, 0, 0
                guide_msg = "🟢 **[판매자/도매처 귀책]** 고객 청구액 **0원**. 도매처에 불량/파손 사진을 전달하여 **도매처 부담 무료 반품/교환**으로 협의·처리하세요."
            else:
                charge_to_customer = w_init_ship + w_ret_ship
                pay_to_wholesale = w_init_ship + w_ret_ship
                my_net_loss = 0
                if "무료배송" in init_ship_type:
                    guide_msg = f"🚨 **[무료배송 상품 단순변심 반품]** 처음 보낼 때 대납했던 초도 배송비({w_init_ship:,}원)까지 합쳐서 **왕복 택배비 총 `{charge_to_customer:,}원`을 고객 환불금에서 차감**하셔야 손해가 나지 않습니다!"
                else:
                    guide_msg = f"💡 **[유료배송 상품 단순변심 반품]** 초기 배송비까지 전액 환불되는 구조라면 **왕복 `{charge_to_customer:,}원`**을 청구하시고, 초기 배송비를 제외하고 환불된다면 **편도 회수비 `{w_ret_ship:,}원`**만 청구하세요!"

            rc_a, rc_b, rc_c = st.columns(3)
            rc_a.metric("💳 고객에게 청구(차감)할 반품비", f"{charge_to_customer:,}원")
            rc_b.metric("🏢 도매처에 정산될 총 왕복 운임", f"{pay_to_wholesale:,}원")
            rc_c.metric("🛡️ 내 스토어 최종 손익 방어", f"{my_net_loss:,}원 (손실 없음)")
            st.info(guide_msg)

        with sub_o3:
            st.subheader("🛡️ 상습 반품·부당 클레임 요주의 고객(블랙컨슈머) 필터 DB")
            st.session_state["blacklist_keywords"] = st.text_area(
                "요주의 연락처 / 수취인명 / 주소 키워드 목록 (쉼표로 구분하여 입력)",
                value=st.session_state["blacklist_keywords"], height=120
            )
            st.info("💡 여기에 등록된 번호나 단어는 1번 탭에서 주문서를 올릴 때 실시간으로 대조되어 발주 전 사전 확인이 가능합니다.")

        with sub_o4:
            st.subheader("💬 위탁판매 상황별 고객 CS(톡톡/문자) 답변 1초 복사함")
            st.caption(f"🔄 사이드바 선택 상품 연동: **`{G_SHORT_NAME}`** · 분류: `{G_CAT}`")
            def_ret_total = (int(G_SHIP) if G_SHIP > 0 else 3000) * 2
            cs_col1, cs_col2, cs_col3, cs_col4 = st.columns(4)
            with cs_col1:
                cs_cust_name = st.text_input("👤 고객명", value="홍길동", key=_gk("cs_cust"))
            with cs_col2:
                cs_prod_name = st.text_input("📦 주문 상품명", value=G_SHORT_NAME, key=_gk("cs_prod"))
            with cs_col3:
                cs_delay_date = st.text_input("🚚 예상 출고일 / 지연 안내일", value="내일(영업일 기준)", key=_gk("cs_delay"))
            with cs_col4:
                cs_return_fee = st.text_input("💵 왕복 반품 배송비", value=f"{def_ret_total:,}원", key=_gk("cs_ret_fee"))

            cs_grid1, cs_grid2 = st.columns(2, gap="large")
            msg_soldout = f"안녕하세요, {cs_cust_name} 고객님! 주문해주신 [{cs_prod_name}] 출고 검수 중 공급처의 갑작스러운 재고 소진으로 부득이하게 정상 발송이 어려운 상황입니다. 결제 금액이 묶이지 않도록 우선 취소 처리를 도와드리고자 하며, 불편을 드려 진심으로 죄송합니다."
            msg_delay = f"안녕하세요, {cs_cust_name} 고객님! 주문해주신 [{cs_prod_name}] 주문량 급증으로 공급처 검수 작업이 다소 지연되어 [{cs_delay_date}] 최우선 출고될 예정입니다. 송장 번호가 나오는 대로 즉시 입력해 드리겠습니다. 감사합니다!"
            if "식품" in G_CAT:
                msg_return = f"안녕하세요, {cs_cust_name} 고객님! [{cs_prod_name}]은 식품 특성상 미개봉·미훼손 상태에 한해 수령 후 7일 이내 단순 변심 반품이 가능하며 왕복 택배비 [{cs_return_fee}]이 발생합니다. 개봉·섭취·포장 훼손이 있는 경우 반품이 제한되는 점 양해 부탁드립니다. 스마트스토어 반품요청을 접수해 주시면 회수 절차를 안내해 드리겠습니다."
            else:
                msg_return = f"안녕하세요, {cs_cust_name} 고객님! [{cs_prod_name}] 단순 변심 반품의 경우 수령 후 7일 이내 미사용·미개봉 상태에 한해 가능하며 왕복 택배비 [{cs_return_fee}]이 발생합니다. 스마트스토어 반품요청을 접수해 주시면 기사님이 방문 수거합니다."
            msg_review = f"안녕하세요, {cs_cust_name} 고객님! 주문하신 [{cs_prod_name}]은 잘 받아보셨나요? 상품이 마음에 드셨다면 잠깐 시간 내어 [구매확정]과 [포토리뷰]를 남겨주시면 스토어 운영에 큰 힘이 됩니다. 감사합니다! 😊"

            with cs_grid1:
                render_copy_box("🚨 1. 도매처 품절/단종 양해 안내", msg_soldout, "cs1", "#dc2626", 220)
                render_copy_box("📦 3. 단순변심 반품 절차 & 배송비 안내", msg_return, "cs3", "#475569", 230)
            with cs_grid2:
                render_copy_box("⏳ 2. 도매처 출고/배송 지연 양해 안내", msg_delay, "cs2", "#d97706", 220)
                render_copy_box("⭐ 4. 배송 완료 후 구매확정 & 리뷰 유도", msg_review, "cs4", "#03c75a", 230)

        with sub_o5:
            st.subheader("⭐ 스마트스토어 고객 리뷰 1:1 맞춤 답글(사장님 댓글) 생성기")
            st.caption(f"🔄 사이드바 선택 상품 연동: **`{G_SHORT_NAME}`** · 분류: `{G_CAT}`")
            if "식품" in G_CAT:
                def_rv_pt = "깔끔한 포장과 넉넉한 구성"
            elif "캠핑" in G_CAT:
                def_rv_pt = "빠른 배송과 튼튼한 마감"
            elif "소형가전" in G_CAT:
                def_rv_pt = "간편한 사용법과 빠른 배송"
            else:
                def_rv_pt = "깔끔한 디자인과 빠른 배송"

            if G_MIN_P > 0:
                def_rv_benefit = "스토어 알림받기 설정 (신상품·재입고 소식 및 행사 안내)"
            else:
                def_rv_benefit = "스토어 찜 & 소식받기 1,000원 할인 쿠폰"

            rv_c1, rv_c2 = st.columns([1.0, 1.3], gap="large")
            with rv_c1:
                rv_prod = st.text_input("리뷰 달린 상품명", value=G_SHORT_NAME, key=_gk("rv_prod"))
                rv_point = st.text_input("칭찬/언급된 포인트", value=def_rv_pt, key=_gk("rv_point"))
                rv_benefit = st.text_input("재구매 유도 혜택 안내", value=def_rv_benefit, key=_gk("rv_benefit"))
                if G_MIN_P > 0:
                    st.caption(f"ℹ️ 판매준수가({G_MIN_P:,}원) 상품이므로 쿠폰 안내 시 실결제가가 준수가 미만으로 내려가지 않게 주의하세요.")

            with rv_c2:
                reply_5star = f"안녕하세요 고객님! 바쁘신 와중에도 정성스러운 별점 5점 리뷰를 남겨주셔서 진심으로 감사드립니다 😊\n구매하신 [{rv_prod}]의 '{rv_point}' 부분에 만족하셨다니 준비한 보람이 느껴져 정말 기쁩니다!\n다음 방문 시 [{rv_benefit}]도 함께 이용해 보세요! 늘 행복하세요 💚"
                reply_3star = f"안녕하세요 고객님! 소중한 시간을 내어 솔직한 사용 후기를 남겨주셔서 감사드립니다.\n[{rv_prod}] 사용 중 말씀해주신 소중한 의견은 공급처 및 검수팀과 즉시 공유하여 한층 더 만족스러운 품질로 개선하겠습니다!\n추가로 불편하신 점이 있다면 언제든 네이버 톡톡으로 말씀해 주세요. 감사합니다!"
                reply_1star = f"안녕하세요 고객님, 먼저 기대하고 주문해주신 [{rv_prod}] 상품으로 인해 불편과 실망을 드려 고개 숙여 사과드립니다.\n번거로우시겠지만 네이버 톡톡으로 사진과 함께 연락 주시면 확인 후 **새 상품 교환 또는 환불 절차**를 가장 빠르게 안내해 드리겠습니다. 다시 한번 죄송합니다."
                render_copy_box("😍 1. [별점 5점 극찬 리뷰용] 재구매 & 단골 유도 감사 답글", reply_5star, "rv5", "#03c75a", 190)
                render_copy_box("🙂 2. [별점 3~4점 아쉬움 리뷰용] 피드백 수용 & 신뢰도 상승 답글", reply_3star, "rv3", "#2563eb", 190)
                render_copy_box("🙇‍♂️ 3. [별점 1~2점 불만/불량 리뷰용] 다른 예비 구매자를 안심시키는 사과 답글", reply_1star, "rv1", "#dc2626", 195)

        with sub_o_card:
            st.subheader("🎁 네이버 톡톡/문자 전송용 '구매 감사 & 포토리뷰 포인트 혜택 안내장(PNG)' 생성기")
            rc_edit, rc_prev = st.columns([1.0, 1.3], gap="large")
            with rc_edit:
                card_store = st.text_input("스토어명 표기", value="트렌드 픽 공식 스마트스토어", key="card_store_in")
                card_text_pt = st.number_input("일반 텍스트 리뷰 적립금 (원)", value=150, step=50, key="card_text_pt")
                card_photo_pt = st.number_input("포토/동영상 리뷰 적립금 (원)", value=500, step=100, key="card_photo_pt")
                card_best_pt = st.number_input("월간 베스트 리뷰 추가 적립금 (원)", value=3000, step=500, key="card_best_pt")
                card_coupon_msg = st.text_input(
                    "단골 재구매 추가 혜택 문구",
                    value="스토어 [알림받기] 누르시면 재구매 할인·신상품 소식을 받아보실 수 있어요!",
                    key="card_coupon_msg",
                )
                if G_MIN_P > 0:
                    st.caption(f"ℹ️ 현재 선택 상품은 판매준수가({G_MIN_P:,}원) 대상입니다. 쿠폰 금액을 직접 적을 때는 준수가를 확인하세요.")

            esc_card_store = html_lib.escape(card_store)
            esc_card_coupon = html_lib.escape(card_coupon_msg)
            with rc_prev:
                thank_card_html = f"""
                <!DOCTYPE html><html><head><meta charset="utf-8">
                <script src="https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"></script>
                </head><body style="margin:0;font-family:'Malgun Gothic',sans-serif;">
                    <button onclick="dlThank()" style="width:100%;background:#03c75a;color:#fff;border:none;padding:15px;border-radius:8px;font-size:16px;font-weight:900;cursor:pointer;margin-bottom:12px;">
                        📸 톡톡/문자 전송용 '포토리뷰 이벤트 안내 카드' PNG 다운로드
                    </button>
                    <div id="thankCard" style="max-width:520px;margin:0 auto;background:#ffffff;border:3px solid #03c75a;border-radius:16px;overflow:hidden;box-shadow:0 4px 12px rgba(0,0,0,0.1);">
                        <div style="background:#03c75a;color:#ffffff;padding:20px;text-align:center;">
                            <div style="font-size:12px;font-weight:800;letter-spacing:1px;opacity:0.9;">THANK YOU FOR YOUR ORDER</div>
                            <div style="font-size:22px;font-weight:900;margin-top:4px;">🎁 [{esc_card_store}] 리뷰 이벤트</div>
                            <div style="font-size:13.5px;margin-top:6px;">상품은 잘 받아보셨나요? 구매확정 후 리뷰를 남겨주시면 네이버페이 포인트를 드립니다!</div>
                        </div>
                        <div style="padding:22px;background:#f8fafc;">
                            <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 18px;margin-bottom:10px;display:flex;justify-content:space-between;align-items:center;">
                                <span style="font-size:14.5px;font-weight:800;color:#334155;">✍️ 일반 텍스트 리뷰 작성 시</span>
                                <span style="font-size:18px;font-weight:900;color:#03c75a;">+{card_text_pt:,}원 적립</span>
                            </div>
                            <div style="background:#ecfdf5;border:2px solid #03c75a;border-radius:10px;padding:14px 18px;margin-bottom:10px;display:flex;justify-content:space-between;align-items:center;">
                                <span style="font-size:15px;font-weight:900;color:#065f46;">📸 포토 / 동영상 리뷰 작성 시</span>
                                <span style="font-size:20px;font-weight:900;color:#e11d48;">+{card_photo_pt:,}원 적립!</span>
                            </div>
                            <div style="background:#1e293b;border-radius:10px;padding:14px 18px;display:flex;justify-content:space-between;align-items:center;color:#ffffff;">
                                <span style="font-size:14.5px;font-weight:800;">👑 베스트 리뷰어 선정 시</span>
                                <span style="font-size:18px;font-weight:900;color:#facc15;">+{card_best_pt:,}원 보너스!</span>
                            </div>
                        </div>
                        <div style="background:#ffffff;padding:14px 20px;border-top:1px solid #e2e8f0;text-align:center;font-size:13.5px;font-weight:800;color:#1e3a8a;">
                            💡 {esc_card_coupon}
                        </div>
                    </div>
                    <script>
                    function dlThank() {{
                        html2canvas(document.getElementById('thankCard'), {{ scale:2, backgroundColor:'#ffffff' }}).then(c => {{
                            const a = document.createElement('a'); a.download='톡톡_포토리뷰이벤트_안내카드.png'; a.href=c.toDataURL('image/png'); a.click();
                        }});
                    }}
                    </script>
                </body></html>
                """
                components.html(thank_card_html, height=480, scrolling=False)

        with sub_o6:
            st.subheader("💌 블로그·카페 '가격/구매처 문의 댓글·쪽지' 1초 답변 & 구매 전환 유도기")
            st.caption(f"🔄 사이드바 선택 상품 연동: **`{G_SHORT_NAME}`**")
            if G_MIN_P > 0:
                def_dm_perk = f"{G_CUTOFF} · 안전 포장 안내"
            else:
                def_dm_perk = f"스토어 알림받기 쿠폰 확인 + {G_CUTOFF}"

            dm_c1, dm_c2, dm_c3 = st.columns(3)
            with dm_c1:
                dm_prod = st.text_input("문의 들어온 상품명", value=G_SHORT_NAME, key=_gk("dm_prod"))
            with dm_c2:
                dm_url = st.text_input("연결할 스마트스토어 주소", value=G_S_URL, key=_gk("dm_url"))
            with dm_c3:
                dm_perk = st.text_input("강조할 출고/구성 혜택", value=def_dm_perk, key=_gk("dm_perk"))

            dm_blog_reply = (
                f"안녕하세요 이웃님! 문의하신 [{dm_prod}] 정보 남겨드립니다 😊\n"
                f"구성·표기 확인하고 정리해 둔 스마트스토어 좌표예요!\n\n"
                f"👉 구매처 바로가기: {dm_url}\n\n"
                f"💡 참고로 결제 전 [{dm_perk}] 안내도 같이 확인해 보세요! 궁금한 점 있으시면 편하게 또 댓글 주세요 💚"
            )
            dm_cafe_note = (
                f"안녕하세요 회원님! 댓글로 문의주신 [{dm_prod}] 구매처 안내 쪽지 드립니다 💌\n"
                f"카페 게시판 규정상 본문에 링크를 직접 못 남겨서 쪽지로 보내드려요!\n\n"
                f"🔗 스토어 결제 링크: {dm_url}\n"
                f"🎁 안내 포인트: {dm_perk}\n\n"
                f"재고 상황에 따라 변동될 수 있으니 필요하실 때 확인해 보시는 걸 추천드려요. 좋은 하루 보내세요!"
            )
            dm_public_nudge = (
                f"안녕하세요! 문의주신 [{dm_prod}] 구매처 링크와 상세 안내는 방금 **네이버 쪽지(또는 비밀댓글)**로 자세하게 보내드렸습니다! 확인해 보시고 알뜰하게 준비하세요 😊"
            )

            render_copy_box("📝 1. [블로그 댓글/비밀댓글용] 친절한 이웃톤 구매좌표 + 안내", dm_blog_reply, "dm1", "#03c75a", 190)
            render_copy_box("💌 2. [네이버 카페 쪽지/대댓글용] 카페 강퇴/스팸 방지용 정중한 안내 쪽지", dm_cafe_note, "dm2", "#2563eb", 190)
            render_copy_box("👀 3. [카페 공개 댓글용] 다른 회원들의 호기심까지 자극하는 '쪽지 발송 완료' 공개 답글", dm_public_nudge, "dm3", "#6d28d9", 150)
# ==================================================================================
    # MENU 4: 🎨 마케팅·사진세탁·발행스케줄러
    # ==================================================================================
    elif main_menu == "🎨 4. 마케팅·사진세탁·발행스케줄러":
        sub_mk1, sub_mk_top3, sub_mk_hook, sub_mk2, sub_mk3, sub_mk4, sub_mk5 = st.tabs([
            "🎨 1. 5종 단품 인포그래픽",
            "🏆 2. Top 3 묶음 기획전 카드",
            "⚡ 3. 상세페이지 3초 후킹 브릿지",
            "🧼 4. 사진 EXIF 세탁 & 썸네일 합성",
            "🛡️ 5. 기본·연휴·클레임방어 배너(3종)",
            "🚀 6. 매거진 목차·SEO·태그10·저품질검사",
            "🔗 7. UTM 추적링크 & 골든타임 발행 스케줄러",
        ])

        def _js_tpl_esc(val):
            return str(val or "").replace("\\", "\\\\").replace("`", "\\`").replace("$", "\\$")

        with sub_mk1:
            st.subheader("🎨 5종 블로그·카페 인포그래픽 스튜디오 (전역 상품 연동 · 사진 추출 · Gemini · 복사/PNG)")
            mk1_top_l, mk1_top_r = st.columns([1.25, 1.15])
            with mk1_top_l:
                st.caption(
                    f"🔄 사이드바 연동 상품: **`{G_NAME}`** · 분류: `{G_CAT}` · 구성: `{G_BUNDLE_LBL}`"
                )
                ref_links = []
                if G_W_URL.startswith("http"):
                    ref_links.append(f"[🔗 도매처 상세 열기]({G_W_URL})")
                for ex_i, ex_u in enumerate(G_EXTRA_URLS):
                    ref_links.append(f"[🔗 보조링크{ex_i + 1} 열기]({ex_u})")
                if ref_links:
                    st.caption("원본 라벨·고시·재고 확인용: " + " · ".join(ref_links))
            with mk1_top_r:
                template_type = st.selectbox(
                    "홍보용 인포그래픽 템플릿 스타일 선택 (5종)",
                    [
                        "① [기본형] 스탠다드 상품 추천 & 스펙 요약 카드",
                        "② [비교형] 타사 일반 제품 VS 우리 스토어 1:1 팩트 비교표",
                        "③ [후기형] 실구매자 베스트 별점 리뷰 3선 모음 카드",
                        "④ [Q&A형] 구매 전 필수 체크! 자주 묻는 질문 & 해답 카드",
                        "⑤ [특가배너형] 타임특가 & 선착순 한정수량 쿠폰 배너",
                    ],
                    key="mk1_tpl_sel",
                )

            if not HAS_COPY_ASSISTANT:
                st.error("⚠️ `copy_assistant.py` 파일이 연동되지 않아 5종 인포그래픽 자동 문구 편집기를 열 수 없습니다. GitHub 저장소 최상위 폴더에 `copy_assistant.py`가 함께 있는지 확인하세요.")
            else:
                st.markdown("---")
                active_draft, draft_ver = render_ai_copy_bar(
                    G_SIG,
                    G_NAME,
                    G_MEMO,
                    G_S_PRICE,
                    G_SHIP,
                    LEGAL_RISK_DICT,
                )

                edit_col, preview_col = st.columns([1.05, 1.25], gap="large")
                with edit_col:
                    f = render_edit_fields(G_SIG, active_draft, draft_ver, template_type, G_S_PRICE, G_S_URL)

                p_name = f["p_name"]
                p_sub = f["p_sub"]
                orig_price = f["orig_price"]
                s_price = f["s_price"]
                ship_info = f["ship_info"]
                disc_rate = f["disc_rate"]
                badge_text = f["badge_text"]
                rating_stars = f["rating_stars"]
                theme_choice = f["theme_choice"]
                s_url = f["s_url"]
                img_url = f["img_url"]
                feat1, feat2, feat3 = f["feat1"], f["feat2"], f["feat3"]
                spec_label1, spec_val1 = f["spec_label1"], f["spec_val1"]
                spec_label2, spec_val2 = f["spec_label2"], f["spec_val2"]
                comp_criteria1, comp_bad1, comp_good1 = f["comp_criteria1"], f["comp_bad1"], f["comp_good1"]
                comp_criteria2, comp_bad2, comp_good2 = f["comp_criteria2"], f["comp_bad2"], f["comp_good2"]
                comp_criteria3, comp_bad3, comp_good3 = f["comp_criteria3"], f["comp_bad3"], f["comp_good3"]
                rev1_user, rev1_text = f["rev1_user"], f["rev1_text"]
                rev2_user, rev2_text = f["rev2_user"], f["rev2_text"]
                rev3_user, rev3_text = f["rev3_user"], f["rev3_text"]
                q1_text, a1_text = f["q1_text"], f["a1_text"]
                q2_text, a2_text = f["q2_text"], f["a2_text"]
                q3_text, a3_text = f["q3_text"], f["a3_text"]
                promo_headline, coupon_text, stock_limit = f["promo_headline"], f["coupon_text"], f["stock_limit"]

                theme_map = {
                    "네이버 그린 (#03c75a)": ("#03c75a", "#e8f8f0"),
                    "다크 네이비 (#1e3a8a)": ("#1e3a8a", "#eff6ff"),
                    "코랄 레드 (#e11d48)": ("#e11d48", "#fff1f2"),
                    "모던 블랙 (#18181b)": ("#18181b", "#f4f4f5"),
                    "퍼플 라벤더 (#6d28d9)": ("#6d28d9", "#f5f3ff"),
                }
                main_color, sub_bg = theme_map.get(theme_choice, ("#03c75a", "#e8f8f0"))
                safe_filename = re.sub(r"[^가-힣a-zA-Z0-9_-]", "_", p_name)[:25] or "smartstore_card"

                esc = lambda x: html_lib.escape(str(x or ""))
                safe_s_url = html_lib.escape(safe_url_val(s_url), quote=True)
                safe_img_url = html_lib.escape(img_url.strip(), quote=True) if img_url.strip() else ""

                img_block = (
                    f'<tr><td colspan="2" align="center" style="padding:16px 24px 6px 24px;background:#fff;">'
                    f'<img src="{safe_img_url}" crossorigin="anonymous" style="max-width:100%;max-height:300px;border-radius:10px;border:1px solid #e5e7eb;" />'
                    f'</td></tr>'
                ) if safe_img_url else ""
                discount_badge_html = (
                    f'<span style="font-size:26px;font-weight:900;color:#e11d48;margin-right:10px;">{disc_rate}% ↓</span>'
                ) if disc_rate > 0 else ""

                price_box_html = f"""
                <tr><td colspan="2" style="padding:14px 24px;background:#ffffff;">
                    <table width="100%" style="border-collapse:collapse;background:{sub_bg};border-radius:10px;border:1px solid {main_color}33;" bgcolor="{sub_bg}">
                        <tr>
                            <td style="padding:15px 20px;width:65%;">
                                <div style="font-size:13px;color:#777;text-decoration:line-through;">정상가 {orig_price:,}원</div>
                                <div style="margin-top:4px;">{discount_badge_html}<span style="font-size:26px;font-weight:900;color:#111;">{s_price:,}원</span></div>
                            </td>
                            <td align="right" style="padding:15px 20px;width:35%;">
                                <span style="background:{main_color};color:#fff;padding:8px 14px;border-radius:8px;font-size:14px;font-weight:800;display:inline-block;">🚚 {esc(ship_info)}</span>
                            </td>
                        </tr>
                    </table>
                </td></tr>
                """

                if "①" in template_type:
                    body_section_html = f"""
                    {price_box_html}
                    <tr><td colspan="2" style="padding:4px 24px 16px 24px;background:#fff;">
                        <table width="100%" style="border-collapse:collapse;border:1px solid #e5e7eb;border-radius:8px;">
                            <tr bgcolor="#f8fafc"><td style="padding:11px 16px;font-size:14px;font-weight:800;color:#1e293b;border-bottom:1px solid #e5e7eb;">📌 핵심 체크포인트 TOP 3</td></tr>
                            <tr><td style="padding:16px;font-size:14.5px;color:#222;line-height:1.85;background:#fff;">
                                <div>✅ <b>POINT 1.</b> {esc(feat1)}</div><div>✅ <b>POINT 2.</b> {esc(feat2)}</div><div>✅ <b>POINT 3.</b> {esc(feat3)}</div>
                            </td></tr>
                        </table>
                    </td></tr>
                    <tr><td colspan="2" style="padding:0 24px 18px 24px;background:#fff;">
                        <table width="100%" style="border-collapse:collapse;border:1px solid #e5e7eb;font-size:13px;">
                            <tr><td width="28%" bgcolor="#f8fafc" style="padding:10px 12px;font-weight:bold;color:#475569;border-bottom:1px solid #e5e7eb;border-right:1px solid #e5e7eb;">{esc(spec_label1)}</td><td width="72%" style="padding:10px 12px;color:#1e293b;border-bottom:1px solid #e5e7eb;">{esc(spec_val1)}</td></tr>
                            <tr><td width="28%" bgcolor="#f8fafc" style="padding:10px 12px;font-weight:bold;color:#475569;border-right:1px solid #e5e7eb;">{esc(spec_label2)}</td><td width="72%" style="padding:10px 12px;color:#1e293b;">{esc(spec_val2)}</td></tr>
                        </table>
                    </td></tr>
                    """
                elif "②" in template_type:
                    body_section_html = f"""
                    {price_box_html}
                    <tr><td colspan="2" style="padding:4px 24px 20px 24px;background:#fff;">
                        <table width="100%" style="border-collapse:collapse;border:2px solid #cbd5e1;font-size:13.5px;text-align:center;">
                            <tr bgcolor="#1e293b" style="color:#fff;font-weight:800;">
                                <td width="24%" style="padding:11px 8px;border:1px solid #334155;">비교 항목</td>
                                <td width="36%" style="padding:11px 8px;border:1px solid #334155;background:#64748b;">😟 일반 저가 구성</td>
                                <td width="40%" style="padding:11px 8px;border:1px solid #334155;background:{main_color};">🏆 우리 스토어 상품</td>
                            </tr>
                            <tr><td bgcolor="#f8fafc" style="padding:12px 8px;font-weight:bold;border:1px solid #cbd5e1;">{esc(comp_criteria1)}</td><td style="padding:12px 10px;color:#64748b;border:1px solid #cbd5e1;">❌ {esc(comp_bad1)}</td><td bgcolor="{sub_bg}" style="padding:12px 10px;color:#111;font-weight:800;border:1px solid #cbd5e1;">⭕ {esc(comp_good1)}</td></tr>
                            <tr><td bgcolor="#f8fafc" style="padding:12px 8px;font-weight:bold;border:1px solid #cbd5e1;">{esc(comp_criteria2)}</td><td style="padding:12px 10px;color:#64748b;border:1px solid #cbd5e1;">❌ {esc(comp_bad2)}</td><td bgcolor="{sub_bg}" style="padding:12px 10px;color:#111;font-weight:800;border:1px solid #cbd5e1;">⭕ {esc(comp_good2)}</td></tr>
                            <tr><td bgcolor="#f8fafc" style="padding:12px 8px;font-weight:bold;border:1px solid #cbd5e1;">{esc(comp_criteria3)}</td><td style="padding:12px 10px;color:#64748b;border:1px solid #cbd5e1;">❌ {esc(comp_bad3)}</td><td bgcolor="{sub_bg}" style="padding:12px 10px;color:#111;font-weight:800;border:1px solid #cbd5e1;">⭕ {esc(comp_good3)}</td></tr>
                        </table>
                    </td></tr>
                    """
                elif "③" in template_type:
                    body_section_html = f"""
                    {price_box_html}
                    <tr><td colspan="2" style="padding:4px 24px 18px 24px;background:#fff;">
                        <div style="font-size:14px;font-weight:900;color:{main_color};margin-bottom:10px;">💬 실구매 고객님들의 리뷰 모음 (직접 입력용)</div>
                        <table width="100%" style="border-collapse:collapse;margin-bottom:10px;background:#f8fafc;border-left:4px solid {main_color};"><tr><td style="padding:12px 16px;"><div style="font-size:12px;font-weight:bold;color:#ca8a04;">{esc(rating_stars)} <span style="color:#64748b;">| {esc(rev1_user)}</span></div><div style="font-size:13.5px;color:#1e293b;">"{esc(rev1_text)}"</div></td></tr></table>
                        <table width="100%" style="border-collapse:collapse;margin-bottom:10px;background:#f8fafc;border-left:4px solid {main_color};"><tr><td style="padding:12px 16px;"><div style="font-size:12px;font-weight:bold;color:#ca8a04;">{esc(rating_stars)} <span style="color:#64748b;">| {esc(rev2_user)}</span></div><div style="font-size:13.5px;color:#1e293b;">"{esc(rev2_text)}"</div></td></tr></table>
                        <table width="100%" style="border-collapse:collapse;background:#f8fafc;border-left:4px solid {main_color};"><tr><td style="padding:12px 16px;"><div style="font-size:12px;font-weight:bold;color:#ca8a04;">{esc(rating_stars)} <span style="color:#64748b;">| {esc(rev3_user)}</span></div><div style="font-size:13.5px;color:#1e293b;">"{esc(rev3_text)}"</div></td></tr></table>
                    </td></tr>
                    """
                elif "④" in template_type:
                    body_section_html = f"""
                    {price_box_html}
                    <tr><td colspan="2" style="padding:4px 24px 18px 24px;background:#fff;">
                        <table width="100%" style="border-collapse:collapse;border:1px solid #e2e8f0;">
                            <tr bgcolor="#f1f5f9"><td style="padding:11px 16px;font-size:14px;font-weight:900;color:#0f172a;border-bottom:1px solid #e2e8f0;">🙋‍♂️ 구매 전 가장 많이 묻는 질문 Q&amp;A</td></tr>
                            <tr><td style="padding:14px 16px;border-bottom:1px solid #f1f5f9;"><div style="font-size:14px;font-weight:800;color:{main_color};">Q1. {esc(q1_text)}</div><div style="font-size:13.5px;color:#334155;">👉 <b>A.</b> {esc(a1_text)}</div></td></tr>
                            <tr><td style="padding:14px 16px;border-bottom:1px solid #f1f5f9;"><div style="font-size:14px;font-weight:800;color:{main_color};">Q2. {esc(q2_text)}</div><div style="font-size:13.5px;color:#334155;">👉 <b>A.</b> {esc(a2_text)}</div></td></tr>
                            <tr><td style="padding:14px 16px;"><div style="font-size:14px;font-weight:800;color:{main_color};">Q3. {esc(q3_text)}</div><div style="font-size:13.5px;color:#334155;">👉 <b>A.</b> {esc(a3_text)}</div></td></tr>
                        </table>
                    </td></tr>
                    """
                else:
                    body_section_html = f"""
                    <tr><td colspan="2" style="padding:16px 24px 8px 24px;background:#fff;">
                        <table width="100%" style="border-collapse:collapse;background:#111827;color:#fff;border-radius:10px;text-align:center;" bgcolor="#111827">
                            <tr><td style="padding:18px 16px;"><div style="font-size:18px;font-weight:900;color:#facc15;margin-bottom:6px;">{esc(promo_headline)}</div><div style="font-size:13.5px;color:#e5e7eb;">🎁 {esc(coupon_text)}</div></td></tr>
                        </table>
                    </td></tr>
                    {price_box_html}
                    <tr><td colspan="2" style="padding:0 24px 18px 24px;background:#fff;">
                        <table width="100%" style="border-collapse:collapse;background:#fef2f2;border:1px dashed #ef4444;border-radius:8px;text-align:center;" bgcolor="#fef2f2">
                            <tr><td style="padding:12px;font-size:13.5px;font-weight:800;color:#b91c1c;">⏰ {esc(stock_limit)}</td></tr>
                        </table>
                    </td></tr>
                    """

                infographic_html = f"""
<table width="100%" style="max-width:620px;margin:0 auto;border-collapse:collapse;font-family:'Malgun Gothic',sans-serif;border:3px solid {main_color};background:#ffffff;border-radius:12px;overflow:hidden;">
    <tr bgcolor="{main_color}">
        <td colspan="2" style="padding:15px 22px;color:#ffffff;background:{main_color};">
            <span style="background:#ffffff;color:{main_color};padding:4px 12px;border-radius:20px;font-size:13px;font-weight:800;">{esc(badge_text)}</span>
            <span style="float:right;font-size:14px;color:#ffffff;font-weight:bold;">만족도 {esc(rating_stars)}</span>
        </td>
    </tr>
    <tr>
        <td colspan="2" style="padding:24px 24px 12px 24px;border-bottom:1px solid #eeeeee;background:#ffffff;">
            <div style="font-size:24px;font-weight:900;color:#111111;line-height:1.35;margin-bottom:8px;">{esc(p_name)}</div>
            <div style="font-size:15px;color:#555555;font-weight:600;">{esc(p_sub)}</div>
        </td>
    </tr>
    {img_block}
    {body_section_html}
    <tr>
        <td colspan="2" align="center" style="padding:6px 24px 24px 24px;background:#ffffff;">
            <a href="{safe_s_url}" target="_blank" style="background:{main_color};color:#ffffff;padding:15px 36px;text-decoration:none;border-radius:8px;font-weight:900;font-size:16px;display:inline-block;">
                👉 네이버 스마트스토어 공식 판매처 바로가기
            </a>
        </td>
    </tr>
</table>
"""

                with preview_col:
                    st.markdown("#### 👀 실시간 프리뷰 & 원클릭 추출 (복사 / PNG 저장)")
                    component_html = f"""
                    <!DOCTYPE html><html><head><meta charset="utf-8">
                    <script src="https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"></script>
                    <style>
                        body {{ margin:0; padding:0; font-family:'Malgun Gothic',sans-serif; background:transparent; }}
                        .action-bar {{ display:flex; flex-direction:column; gap:10px; margin-bottom:14px; }}
                        .big-btn {{ width:100%; padding:18px 20px; font-size:18px; font-weight:900; border-radius:10px; cursor:pointer; border:none; box-shadow:0 4px 8px rgba(0,0,0,0.12); }}
                        .btn-png {{ background:#111827; color:#ffffff; }}
                        .btn-copy {{ background:{main_color}; color:#ffffff; }}
                        #status-msg {{ text-align:center; font-weight:800; font-size:14.5px; padding:10px; border-radius:8px; margin-bottom:12px; display:none; }}
                        #capture-wrapper {{ background:#ffffff; padding:12px; border-radius:14px; display:inline-block; width:100%; box-sizing:border-box; }}
                    </style></head>
                    <body>
                        <div class="action-bar">
                            <button class="big-btn btn-png" onclick="downloadPNG()">📸 인포그래픽 고화질 PNG 사진으로 다운로드</button>
                            <button class="big-btn btn-copy" onclick="copyInfographic()">📋 블로그/카페 표 서식 통째로 복사하기 (Ctrl+V)</button>
                        </div>
                        <div id="status-msg"></div>
                        <div id="capture-wrapper">{infographic_html}</div>
                        <script>
                        function showMessage(text, bg, col) {{
                            const m = document.getElementById('status-msg');
                            m.innerText = text; m.style.backgroundColor = bg; m.style.color = col; m.style.display = 'block';
                            setTimeout(() => {{ m.style.display = 'none'; }}, 4500);
                        }}
                        function copyInfographic() {{
                            const area = document.getElementById('capture-wrapper');
                            const range = document.createRange(); range.selectNode(area);
                            const sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(range);
                            document.execCommand('copy'); sel.removeAllRanges();
                            showMessage('✅ 복사되었습니다! 블로그/카페 본문에 Ctrl+V 하세요.', '#dcfce7', '#166534');
                        }}
                        function downloadPNG() {{
                            const target = document.getElementById('capture-wrapper');
                            showMessage('⏳ 고화질 PNG 생성 중...', '#fef3c7', '#92400e');
                            html2canvas(target, {{ scale: 2, useCORS: true, allowTaint: true, backgroundColor: '#ffffff' }}).then(canvas => {{
                                const link = document.createElement('a');
                                link.download = '{safe_filename}_인포그래픽.png';
                                link.href = canvas.toDataURL('image/png');
                                link.click();
                                showMessage('🎉 PNG 이미지 저장 완료!', '#dbeafe', '#1e40af');
                            }});
                        }}
                        </script>
                    </body></html>
                    """
                    components.html(component_html, height=880, scrolling=True)

        with sub_mk_top3:
            st.subheader("🏆 블로그·카페 '연관 상품 묶음 홍보(큐레이션 Top 3)' 기획전 카드 생성기")
            st.caption(f"🔄 사이드바 선택 상품(**`{G_SHORT_NAME}`**)이 **BEST 1**로 자동 배치되고, 나머지 시트 상품이 BEST 2·3으로 이어집니다.")

            def _quick_item_desc(item_name, item_memo):
                ic = detect_category(item_name, item_memo)
                ib = detect_bundle_mode(item_name, item_memo)
                if ib == "combo":
                    return "두 가지 구성을 한 번에 챙기는 실속 조합 세트"
                if ib == "double":
                    return "넉넉하게 나눠 쓰기 좋은 2세트 구성"
                if "오일" in ic:
                    return "샐러드·구이·일상 요리에 두루 쓰기 좋은 오일 구성"
                if "가공식품" in ic:
                    return "집밥 반찬·간편 식사·선물용으로 넉넉한 구성"
                if "일반식품" in ic:
                    return "가정용 보관과 선물 구성으로 무난한 식품 아이템"
                if "캠핑" in ic:
                    return "야외 나들이·캠핑에 간편하게 챙기는 실용 아이템"
                if "소형가전" in ic:
                    return "일상·사무실·차량에서 손쉽게 쓰는 실용 소형가전"
                return "일상 활용도와 실용성을 함께 챙긴 추천 구성"

            n_rows = len(df)
            if G_HAS_PROD and n_rows > 0:
                order_indices = [G_IDX] + [i for i in range(n_rows) if i != G_IDX]
            else:
                order_indices = list(range(n_rows))

            def _pick_row_by_pos(pos):
                if not order_indices:
                    return {}
                return df.iloc[order_indices[pos % len(order_indices)]]

            r0 = _pick_row_by_pos(0)
            r1 = _pick_row_by_pos(1)
            r2 = _pick_row_by_pos(2)

            if "식품" in G_CAT:
                def_cur_title = "🍽️ 집밥·선물용 인기 식품 추천 BEST 3 총정리"
                def_cur_sub = "가정용 쟁임부터 명절·집들이 선물까지 용량·구성을 한눈에 비교해 보세요."
            elif "캠핑" in G_CAT:
                def_cur_title = "⛺ 캠핑·피크닉 실용 장비 BEST 3 총정리"
                def_cur_sub = "초보자도 간편하게 챙기는 실속 구성 3종을 모았습니다."
            elif "소형가전" in G_CAT:
                def_cur_title = "⚡ 일상·사무실 실용 소형가전 BEST 3 총정리"
                def_cur_sub = "사용법과 인증 정보까지 꼼꼼히 확인해 고른 3종 모음입니다."
            else:
                def_cur_title = "✨ 오늘의 스토어 추천 아이템 BEST 3 총정리"
                def_cur_sub = "실용성과 구성 구성을 한눈에 비교할 수 있는 추천 3종입니다."

            picked_mins = []
            for rr in (r0, r1, r2):
                mp = extract_min_price_warning(str(rr.get("메모_str", ""))) if hasattr(rr, "get") else 0
                if mp > 0:
                    picked_mins.append(f"`{clean_short_name(rr.get('상품명', ''))[:16]}`({mp:,}원)")
            if picked_mins:
                st.caption("⚠️ 판매준수가 확인 필요: " + ", ".join(picked_mins) + " — 쿠폰 적용 후 실결제가가 준수가 미만으로 내려가지 않게 주의하세요.")

            t3_edit, t3_prev = st.columns([1.05, 1.25], gap="large")
            with t3_edit:
                curation_title = st.text_input("🎉 기획전 메인 타이틀", value=def_cur_title, key=_gk("t3_title"))
                curation_sub = st.text_input("💬 기획전 서브 설명", value=def_cur_sub, key=_gk("t3_sub"))

                st.markdown("##### 🥇 BEST 1 상품 설정 (사이드바 선택 상품)")
                b1_n_def = str(r0.get("상품명", G_NAME)) if hasattr(r0, "get") else G_NAME
                b1_m_def = str(r0.get("메모_str", "")) if hasattr(r0, "get") else G_MEMO
                b1_name = st.text_input("상품 1 이름", value=b1_n_def, key=_gk("t3_b1_n"))
                b1_price = st.number_input("상품 1 판매가", value=max(0, int(r0.get("판매가_num", G_S_PRICE))) if hasattr(r0, "get") else G_S_PRICE, step=500, min_value=0, key=_gk("t3_b1_p"))
                b1_desc = st.text_input("상품 1 한줄 매력", value=_quick_item_desc(b1_n_def, b1_m_def), key=_gk("t3_b1_d"))
                b1_url = st.text_input("상품 1 스토어 링크", value=safe_url_val(r0.get("스마트스토어링크")) if hasattr(r0, "get") else G_S_URL, key=_gk("t3_b1_u"))

                st.markdown("##### 🥈 BEST 2 상품 설정")
                b2_n_def = str(r1.get("상품명", "추천 상품 2")) if hasattr(r1, "get") else "추천 상품 2"
                b2_m_def = str(r1.get("메모_str", "")) if hasattr(r1, "get") else ""
                b2_name = st.text_input("상품 2 이름", value=b2_n_def, key=_gk("t3_b2_n"))
                b2_price = st.number_input("상품 2 판매가", value=max(0, int(r1.get("판매가_num", 0))) if hasattr(r1, "get") else 0, step=500, min_value=0, key=_gk("t3_b2_p"))
                b2_desc = st.text_input("상품 2 한줄 매력", value=_quick_item_desc(b2_n_def, b2_m_def), key=_gk("t3_b2_d"))
                b2_url = st.text_input("상품 2 스토어 링크", value=safe_url_val(r1.get("스마트스토어링크")) if hasattr(r1, "get") else "https://smartstore.naver.com/", key=_gk("t3_b2_u"))

                st.markdown("##### 🥉 BEST 3 상품 설정")
                b3_n_def = str(r2.get("상품명", "추천 상품 3")) if hasattr(r2, "get") else "추천 상품 3"
                b3_m_def = str(r2.get("메모_str", "")) if hasattr(r2, "get") else ""
                b3_name = st.text_input("상품 3 이름", value=b3_n_def, key=_gk("t3_b3_n"))
                b3_price = st.number_input("상품 3 판매가", value=max(0, int(r2.get("판매가_num", 0))) if hasattr(r2, "get") else 0, step=500, min_value=0, key=_gk("t3_b3_p"))
                b3_desc = st.text_input("상품 3 한줄 매력", value=_quick_item_desc(b3_n_def, b3_m_def), key=_gk("t3_b3_d"))
                b3_url = st.text_input("상품 3 스토어 링크", value=safe_url_val(r2.get("스마트스토어링크")) if hasattr(r2, "get") else "https://smartstore.naver.com/", key=_gk("t3_b3_u"))

            e_t3 = lambda x: html_lib.escape(str(x or ""))
            t3_safe_fname = re.sub(r"[^가-힣a-zA-Z0-9_-]", "_", G_SHORT_NAME)[:20] or "Top3"
            top3_card_html = f"""
<table width="100%" style="max-width:640px;margin:0 auto;border-collapse:collapse;font-family:'Malgun Gothic',sans-serif;border:3px solid #1e293b;background:#ffffff;border-radius:12px;overflow:hidden;">
    <tr bgcolor="#1e293b">
        <td style="padding:20px 24px;color:#ffffff;text-align:center;">
            <div style="font-size:12px;color:#facc15;font-weight:900;letter-spacing:1px;margin-bottom:4px;">MD CURATION BEST 3 SELECTION</div>
            <div style="font-size:21px;font-weight:900;margin-bottom:6px;">{e_t3(curation_title)}</div>
            <div style="font-size:13.5px;color:#cbd5e1;">{e_t3(curation_sub)}</div>
        </td>
    </tr>
    <tr>
        <td style="padding:18px 22px;border-bottom:1px solid #e2e8f0;background:#f8fafc;">
            <span style="background:#e11d48;color:#fff;padding:3px 10px;border-radius:6px;font-size:12px;font-weight:900;">🥇 BEST 1</span>
            <div style="font-size:18px;font-weight:900;color:#111;margin:8px 0 4px 0;">{e_t3(b1_name)}</div>
            <div style="font-size:13.5px;color:#475569;margin-bottom:10px;">✔️ {e_t3(b1_desc)}</div>
            <div style="display:flex;justify-content:space-between;align-items:center;">
                <span style="font-size:20px;font-weight:900;color:#e11d48;">판매가 {b1_price:,}원</span>
                <a href="{html_lib.escape(safe_url_val(b1_url), quote=True)}" target="_blank" style="background:#03c75a;color:#fff;padding:8px 18px;border-radius:6px;text-decoration:none;font-size:13px;font-weight:800;">👉 스토어 보러가기</a>
            </div>
        </td>
    </tr>
    <tr>
        <td style="padding:18px 22px;border-bottom:1px solid #e2e8f0;background:#ffffff;">
            <span style="background:#2563eb;color:#fff;padding:3px 10px;border-radius:6px;font-size:12px;font-weight:900;">🥈 BEST 2</span>
            <div style="font-size:18px;font-weight:900;color:#111;margin:8px 0 4px 0;">{e_t3(b2_name)}</div>
            <div style="font-size:13.5px;color:#475569;margin-bottom:10px;">✔️ {e_t3(b2_desc)}</div>
            <div style="display:flex;justify-content:space-between;align-items:center;">
                <span style="font-size:20px;font-weight:900;color:#2563eb;">판매가 {b2_price:,}원</span>
                <a href="{html_lib.escape(safe_url_val(b2_url), quote=True)}" target="_blank" style="background:#03c75a;color:#fff;padding:8px 18px;border-radius:6px;text-decoration:none;font-size:13px;font-weight:800;">👉 스토어 보러가기</a>
            </div>
        </td>
    </tr>
    <tr>
        <td style="padding:18px 22px;background:#f8fafc;">
            <span style="background:#0d9488;color:#fff;padding:3px 10px;border-radius:6px;font-size:12px;font-weight:900;">🥉 BEST 3</span>
            <div style="font-size:18px;font-weight:900;color:#111;margin:8px 0 4px 0;">{e_t3(b3_name)}</div>
            <div style="font-size:13.5px;color:#475569;margin-bottom:10px;">✔️ {e_t3(b3_desc)}</div>
            <div style="display:flex;justify-content:space-between;align-items:center;">
                <span style="font-size:20px;font-weight:900;color:#0d9488;">판매가 {b3_price:,}원</span>
                <a href="{html_lib.escape(safe_url_val(b3_url), quote=True)}" target="_blank" style="background:#03c75a;color:#fff;padding:8px 18px;border-radius:6px;text-decoration:none;font-size:13px;font-weight:800;">👉 스토어 보러가기</a>
            </div>
        </td>
    </tr>
</table>
"""
            with t3_prev:
                st.markdown("#### 👀 Top 3 큐레이션 프리뷰 & 추출")
                t3_comp = f"""
                <!DOCTYPE html><html><head><meta charset="utf-8">
                <script src="https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"></script>
                <style>
                    body {{ margin:0; padding:0; font-family:'Malgun Gothic',sans-serif; background:transparent; }}
                    .btn {{ width:100%; padding:15px; font-size:16px; font-weight:900; border:none; border-radius:8px; cursor:pointer; margin-bottom:8px; color:#fff; }}
                </style></head>
                <body>
                    <button class="btn" style="background:#111827;" onclick="dlT3()">📸 Top 3 기획전 카드 PNG 사진으로 저장</button>
                    <button class="btn" style="background:#03c75a;" onclick="cpT3()">📋 블로그/카페 표 서식 통째로 복사 (Ctrl+V)</button>
                    <div id="t3Msg" style="display:none;text-align:center;font-weight:bold;color:#16a34a;margin-bottom:8px;">✅ 복사 완료! 블로그에 붙여넣으세요!</div>
                    <div id="t3Wrap" style="background:#fff;padding:10px;border-radius:12px;">{top3_card_html}</div>
                    <script>
                    function cpT3() {{
                        const r = document.createRange(); r.selectNode(document.getElementById('t3Wrap'));
                        const s = window.getSelection(); s.removeAllRanges(); s.addRange(r);
                        document.execCommand('copy'); s.removeAllRanges();
                        document.getElementById('t3Msg').style.display='block';
                    }}
                    function dlT3() {{
                        html2canvas(document.getElementById('t3Wrap'), {{ scale:2, backgroundColor:'#ffffff' }}).then(c => {{
                            const a = document.createElement('a'); a.download='Top3_{t3_safe_fname}_기획전.png'; a.href=c.toDataURL('image/png'); a.click();
                        }});
                    }}
                    </script>
                </body></html>
                """
                components.html(t3_comp, height=780, scrolling=True)

        with sub_mk_hook:
            st.subheader("⚡ 도매처 상세페이지 '통이미지' 3초 후킹 설득 브릿지 생성기")
            st.caption(f"🔄 사이드바 선택 상품 자동 연동: **`{G_SHORT_NAME}`** (분류: `{G_CAT}`)")
            def_hk_prob, def_hk_sol, def_hk_guar = suggest_hooks_by_category(G_CAT, G_NAME)
            hk1, hk2 = st.columns([1.0, 1.3], gap="large")
            with hk1:
                hk_problem = st.text_input("😟 고객이 겪던 기존 불편함 (문제 제기)", value=def_hk_prob, key=_gk("hk_prob"))
                hk_solution = st.text_input("💡 우리 상품만의 안내 포인트", value=def_hk_sol, key=_gk("hk_sol"))
                hk_guarantee = st.text_input("🛡️ 고객 안심 안내 문구", value=def_hk_guar, key=_gk("hk_guar"))

            hk_safe_fname = re.sub(r"[^가-힣a-zA-Z0-9_-]", "_", G_SHORT_NAME)[:20] or "hook"
            hook_html = f"""
            <!DOCTYPE html><html><head><meta charset="utf-8">
            <script src="https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"></script>
            </head><body style="margin:0;font-family:'Malgun Gothic',sans-serif;">
                <button onclick="dlHook()" style="width:100%;background:#e11d48;color:#fff;border:none;padding:15px;border-radius:8px;font-size:16px;font-weight:900;cursor:pointer;margin-bottom:12px;">
                    📸 상세페이지 삽입용 '3초 후킹 브릿지' PNG 이미지 다운로드
                </button>
                <div id="hookBox" style="background:#111827;color:#ffffff;padding:30px 26px;border-radius:14px;text-align:center;max-width:650px;margin:0 auto;border:4px solid #facc15;">
                    <div style="background:#e11d48;color:#fff;display:inline-block;padding:5px 16px;border-radius:20px;font-size:13px;font-weight:900;margin-bottom:14px;">잠깐! 결제 전 꼭 확인하세요</div>
                    <div style="font-size:21px;font-weight:900;color:#fca5a5;line-height:1.4;margin-bottom:18px;">"{html_lib.escape(hk_problem)}"</div>
                    <div style="background:#1f2937;padding:18px;border-radius:10px;border-left:5px solid #34d399;text-align:left;margin-bottom:14px;">
                        <div style="font-size:13px;color:#34d399;font-weight:800;margin-bottom:4px;">✅ WHY CHECK THIS (핵심 안내 포인트)</div>
                        <div style="font-size:16px;font-weight:900;color:#ffffff;line-height:1.5;">{html_lib.escape(hk_solution)}</div>
                    </div>
                    <div style="font-size:14.5px;font-weight:800;color:#facc15;">🛡️ 안내드립니다: {html_lib.escape(hk_guarantee)}</div>
                </div>
                <script>
                function dlHook() {{
                    html2canvas(document.getElementById('hookBox'), {{ scale:2, backgroundColor:'#111827' }}).then(c => {{
                        const a = document.createElement('a'); a.download='3초후킹브릿지_{hk_safe_fname}.png'; a.href=c.toDataURL('image/png'); a.click();
                    }});
                }}
                </script>
            </body></html>
            """
            with hk2:
                components.html(hook_html, height=410, scrolling=False)

        with sub_mk2:
            st.subheader("🧼 도매처 원본 사진 '해시·EXIF 세탁(중복 문서 회피)' & 1000x1000 썸네일 합성기")
            st.caption(f"🔄 사이드바 선택 상품 자동 반영: **`{G_SHORT_NAME}`** · 분류: `{G_CAT}` · 구성: `{G_BUNDLE_LBL}`")
            if "식품" in G_CAT:
                st.caption("ℹ️ 실존 브랜드 식품 사진은 가공·업로드 전 도매처의 이미지 사용 허용 여부를 먼저 확인하세요.")
            def_tl, def_tr, def_btm = suggest_thumb_badges(G_CAT, G_FACTS, G_BUNDLE)

            th_c1, th_c2 = st.columns([1.05, 1.25], gap="large")
            with th_c1:
                wash_mode = st.radio(
                    "🛠️ 작업 모드 선택",
                    [
                        "🧹 [블로그 본문용] 배지 없이 깔끔한 '원본 사진 해시·EXIF 세탁 모드'",
                        "🖼️ [스마트스토어 썸네일용] 1000x1000 정사각형 배지·테두리 합성 모드",
                    ],
                    key="wash_mode_sel",
                )
                bright_adj = st.slider("☀️ 미세 밝기 보정 (AI 중복 판정 회피용, 102~105% 권장)", 95, 115, 103, key="bright_adj_sl")
                contrast_adj = st.slider("🎨 미세 대비·선명도 보정 (102~105% 권장)", 95, 115, 103, key="contrast_adj_sl")
                crop_zoom = st.slider("✂️ 미세 가장자리 크롭 확대율 (해시값 변경용, 1~3% 권장)", 0, 8, 2, key="crop_zoom_sl")

                if "🖼️" in wash_mode:
                    th_top_left = st.text_input("🏷️ 좌측 상단 스티커 배지", value=def_tl, key=_gk("th_tl"))
                    th_top_right = st.text_area("🔥 우측 상단 원형 강조 배지 (줄바꿈 2줄 권장)", value=def_tr, height=70, key=_gk("th_tr"))
                    th_bottom_bar = st.text_input("📢 하단 와이드 배너 문구", value=def_btm, key=_gk("th_btm"))
                    th_color = st.selectbox("🎨 프레임 & 배지 컬러", ["#03c75a", "#e11d48", "#1e3a8a", "#111827", "#d97706"], key="th_color_sel")
                    th_border_px = st.slider("🔲 정사각형 외곽 테두리 두께 (px)", min_value=0, max_value=40, value=18, key="th_border_sl")
                else:
                    th_top_left, th_top_right, th_bottom_bar = "", "", ""
                    th_color = "#03c75a"
                    th_border_px = 4

            th_bottom_js = _js_tpl_esc(th_bottom_bar)
            th_left_js = _js_tpl_esc(th_top_left)
            th_right_js = _js_tpl_esc(th_top_right).replace("\n", "\\n")
            th_safe_fname = re.sub(r"[^가-힣a-zA-Z0-9_-]", "_", G_SHORT_NAME)[:20] or "image"

            with th_c2:
                thumb_html = f"""
                <!DOCTYPE html><html><head><meta charset="utf-8">
                <style>
                    body {{ margin:0; padding:0; font-family:'Malgun Gothic',sans-serif; background:transparent; }}
                    .ctrl-box {{ background:#1e293b; color:#fff; padding:14px; border-radius:10px; margin-bottom:12px; display:flex; justify-content:space-between; align-items:center; gap:8px; }}
                    .dl-btn {{ background:{th_color}; color:#fff; border:none; padding:12px 20px; border-radius:8px; font-size:15px; font-weight:900; cursor:pointer; white-space:nowrap; }}
                    canvas {{ width:430px; height:430px; border-radius:10px; background:#fff; display:block; margin:0 auto; box-shadow:0 4px 12px rgba(0,0,0,0.2); }}
                </style></head>
                <body>
                    <div class="ctrl-box">
                        <div>
                            <div style="font-size:13px;font-weight:bold;margin-bottom:4px;">📂 1. 세탁/합성할 도매처 상품 사진 선택</div>
                            <input type="file" id="imgInput" accept="image/*" style="font-size:13px;" />
                        </div>
                        <button class="dl-btn" onclick="downloadThumb()">📸 세탁 완료 새 이미지 저장</button>
                    </div>
                    <canvas id="thumbCanvas" width="1000" height="1000"></canvas>
                    <script>
                    const canvas = document.getElementById('thumbCanvas');
                    const ctx = canvas.getContext('2d');
                    let loadedImg = null;
                    function drawCanvas() {{
                        ctx.filter = 'none';
                        ctx.fillStyle = '#ffffff'; ctx.fillRect(0, 0, 1000, 1000);
                        if (loadedImg) {{
                            ctx.filter = 'brightness({bright_adj}%) contrast({contrast_adj}%)';
                            const zoomFactor = 1.0 + ({crop_zoom} / 100.0);
                            const s = Math.max(1000 / loadedImg.width, 1000 / loadedImg.height) * zoomFactor;
                            ctx.drawImage(loadedImg, (1000 - loadedImg.width*s)/2, (1000 - loadedImg.height*s)/2, loadedImg.width*s, loadedImg.height*s);
                            ctx.filter = 'none';
                        }} else {{
                            ctx.fillStyle = '#94a3b8'; ctx.font = 'bold 32px Malgun Gothic'; ctx.textAlign = 'center';
                            ctx.fillText('위 [파일 선택]을 눌러 도매처 사진을 올려주세요', 500, 465);
                            ctx.font = '24px Malgun Gothic';
                            ctx.fillText('(EXIF 메타데이터 제거 + 해시값 세탁 적용)', 500, 515);
                        }}
                        const btm = `{th_bottom_js}`;
                        if (btm.trim() !== '') {{
                            ctx.fillStyle = 'rgba(17,24,39,0.88)'; ctx.fillRect(0, 870, 1000, 130);
                            ctx.fillStyle = '#facc15'; ctx.font = '900 40px Malgun Gothic'; ctx.textAlign = 'center'; ctx.fillText(btm, 500, 948);
                        }}
                        if ({th_border_px} > 0) {{
                            ctx.strokeStyle = '{th_color}'; ctx.lineWidth = {th_border_px} * 2; ctx.strokeRect(0, 0, 1000, 1000);
                        }}
                        const tl = `{th_left_js}`;
                        if (tl.trim() !== '') {{
                            ctx.fillStyle = '{th_color}'; ctx.beginPath(); ctx.roundRect(45, 45, 340, 95, 18); ctx.fill();
                            ctx.fillStyle = '#fff'; ctx.font = '900 40px Malgun Gothic'; ctx.textAlign = 'center'; ctx.fillText(tl, 215, 107);
                        }}
                        const tr = `{th_right_js}`;
                        if (tr.trim() !== '') {{
                            ctx.fillStyle = '#e11d48'; ctx.beginPath(); ctx.arc(870, 130, 90, 0, Math.PI*2); ctx.fill();
                            ctx.lineWidth = 6; ctx.strokeStyle = '#fff'; ctx.stroke();
                            ctx.fillStyle = '#fff'; ctx.font = '900 36px Malgun Gothic'; ctx.textAlign = 'center';
                            const lns = tr.split('\\n');
                            if (lns.length > 1) {{ ctx.fillText(lns[0], 870, 118); ctx.fillText(lns[1], 870, 165); }}
                            else {{ ctx.fillText(lns[0], 870, 142); }}
                        }}
                    }}
                    document.getElementById('imgInput').addEventListener('change', function(e) {{
                        const f = e.target.files[0]; if (!f) return;
                        const r = new FileReader();
                        r.onload = function(ev) {{ const img = new Image(); img.onload = function() {{ loadedImg = img; drawCanvas(); }}; img.src = ev.target.result; }};
                        r.readAsDataURL(f);
                    }});
                    function downloadThumb() {{
                        const a = document.createElement('a');
                        a.download = '세탁완료_{th_safe_fname}_' + Date.now() + '.png';
                        a.href = canvas.toDataURL('image/png');
                        a.click();
                    }}
                    drawCanvas();
                    </script>
                </body></html>
                """
                components.html(thumb_html, height=550, scrolling=False)

        with sub_mk3:
            st.subheader("🛡️ 상세페이지 기본 공지 · 연휴 휴무 공지 · 상품군별 억지 반품 방어 배너 생성기")
            st.caption(f"🔄 사이드바 선택 상품 연동: **`{G_SHORT_NAME}`** (분류: `{G_CAT}` · 왕복 반품 참고: `{(int(G_SHIP) if G_SHIP > 0 else 3000) * 2:,}원`)")
            banner_mode = st.radio(
                "생성할 상세페이지 배너 종류 선택 (3종)",
                [
                    "① [상시용] 상세페이지 상·하단 기본 배송/교환/CS 정책 안내 배너",
                    "② [연휴·명절·휴가철 긴급용] 택배 마감일 & 순차 출고 재개일 안내 배너",
                    "③ [억지 반품·무상 클레임 방어용] 상품군별 공정 특성(불량 비해당 사유) 필독 배너",
                ],
                key="banner_mode_sel",
            )

            bn_c1, bn_c2 = st.columns([1.0, 1.3], gap="large")
            if "①" in banner_mode:
                def_ret_amt = (int(G_SHIP) if G_SHIP > 0 else 3000) * 2
                if "식품" in G_CAT:
                    def_ret_policy = f"수령 후 7일 이내 미개봉·미훼손 상태 접수 가능 (개봉·섭취 후 반품 제한 / 단순변심 왕복 {def_ret_amt:,}원)"
                else:
                    def_ret_policy = f"수령 후 7일 이내 접수 가능 (초기불량 판매자 부담 / 단순변심 왕복 {def_ret_amt:,}원)"
                with bn_c1:
                    bn_store_name = st.text_input("🏪 내 스마트스토어 이름", value="트렌드 픽 공식 스토어", key="bn_store_name")
                    bn_cutoff = st.text_input("⏰ 당일출고 마감 시간", value=G_CUTOFF, key=_gk("bn_cutoff"))
                    bn_courier = st.text_input("🚚 지정 택배사 및 배송기간", value="CJ대한통운 / 한진택배 등 (도매처 기준 출고 후 1~2일 내 수령)", key="bn_courier")
                    bn_return_rule = st.text_input("🔄 교환/반품 핵심 안내", value=def_ret_policy, key=_gk("bn_ret_rule"))
                    bn_cs_time = st.text_input("☎️ 고객센터 운영 안내", value="네이버 톡톡 문의: 평일 10:00 ~ 17:00 (점심시간 12:00~13:00)", key="bn_cs_time")

                with bn_c2:
                    notice_banner_html = f"""
                    <!DOCTYPE html><html><head><meta charset="utf-8">
                    <script src="https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"></script>
                    <style>
                        body {{ margin:0; padding:0; font-family:'Malgun Gothic',sans-serif; background:transparent; }}
                        .dl-bar {{ width:100%; background:#111827; color:#fff; border:none; padding:15px; border-radius:8px; font-size:16px; font-weight:900; cursor:pointer; margin-bottom:12px; }}
                    </style></head>
                    <body>
                        <button class="dl-bar" onclick="dlNotice()">📸 상세페이지 상시 공지 배너 PNG 다운로드</button>
                        <div id="noticeBox" style="background:#ffffff; border:3px solid #1e293b; border-radius:12px; overflow:hidden; max-width:680px; margin:0 auto;">
                            <div style="background:#1e293b; color:#ffffff; padding:18px 24px; text-align:center;">
                                <div style="font-size:13px; color:#38bdf8; font-weight:800; margin-bottom:4px;">OFFICIAL STORE DELIVERY &amp; CS POLICY</div>
                                <div style="font-size:22px; font-weight:900;">[{html_lib.escape(bn_store_name)}] 주문 및 배송·교환 필수 안내</div>
                            </div>
                            <div style="padding:22px 26px; font-size:14.5px; color:#1e293b; line-height:1.9;">
                                <div style="margin-bottom:10px;">🚀 <b>출고 마감 안내:</b> {html_lib.escape(bn_cutoff)}</div>
                                <div style="margin-bottom:10px;">🚚 <b>택배사 및 배송:</b> {html_lib.escape(bn_courier)}</div>
                                <div style="margin-bottom:10px;">🔄 <b>교환 및 반품 기준:</b> {html_lib.escape(bn_return_rule)}</div>
                                <div>💬 <b>고객센터(CS) 안내:</b> {html_lib.escape(bn_cs_time)}</div>
                            </div>
                            <div style="background:#f8fafc; padding:12px 24px; border-top:1px solid #e2e8f0; font-size:12.5px; color:#64748b; text-align:center;">
                                ※ 사전 협의 없이 임의 반품하거나 상품 택(Tag)/포장 훼손 시 교환 및 환불이 제한될 수 있습니다.
                            </div>
                        </div>
                        <script>
                        function dlNotice() {{
                            html2canvas(document.getElementById('noticeBox'), {{ scale: 2, backgroundColor: '#ffffff' }}).then(canvas => {{
                                const a = document.createElement('a'); a.download = '스마트스토어_상세페이지_공지배너.png'; a.href = canvas.toDataURL('image/png'); a.click();
                            }});
                        }}
                        </script>
                    </body></html>
                    """
                    components.html(notice_banner_html, height=430, scrolling=False)

            elif "②" in banner_mode:
                with bn_c1:
                    hol_title = st.text_input("🗓️ 연휴/휴무 명칭", value="징검다리 연휴 및 공휴일 택배 배송 안내", key="hol_title")
                    hol_deadline = st.text_input("🛑 연휴 전 정상 출고 마감일시", value="연휴 전 평일 오후 1시 결제 완료 건까지 당일 출고 (도매처 기준)", key="hol_deadline")
                    hol_period = st.text_input("⏸️ 택배사 집하 중단 기간", value="연휴 기간 중 집하 중단 (주문 접수는 24시간 정상 가능)", key="hol_period")
                    hol_resume = st.text_input("🚀 정상 순차 발송 재개일", value="연휴 직후 첫 영업일부터 결제순 순차 출고", key="hol_resume")

                with bn_c2:
                    holiday_banner_html = f"""
                    <!DOCTYPE html><html><head><meta charset="utf-8">
                    <script src="https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"></script>
                    <style>
                        body {{ margin:0; padding:0; font-family:'Malgun Gothic',sans-serif; background:transparent; }}
                        .dl-bar {{ width:100%; background:#dc2626; color:#fff; border:none; padding:15px; border-radius:8px; font-size:16px; font-weight:900; cursor:pointer; margin-bottom:12px; }}
                    </style></head>
                    <body>
                        <button class="dl-bar" onclick="dlHol()">📸 연휴 배송 휴무 긴급 공지 배너 PNG 다운로드</button>
                        <div id="holBox" style="background:#ffffff; border:4px solid #dc2626; border-radius:14px; overflow:hidden; max-width:680px; margin:0 auto;">
                            <div style="background:#dc2626; color:#ffffff; padding:18px 24px; text-align:center;">
                                <div style="font-size:13px; color:#fef08a; font-weight:900; margin-bottom:4px;">📢 HOLIDAY DELIVERY SCHEDULE NOTICE</div>
                                <div style="font-size:23px; font-weight:900;">🚚 {html_lib.escape(hol_title)}</div>
                            </div>
                            <div style="padding:24px 26px; font-size:15px; color:#1e293b; line-height:2.0; background:#fff1f2;">
                                <div style="background:#ffffff; padding:12px 16px; border-radius:8px; margin-bottom:10px; border-left:5px solid #16a34a;">
                                    ✅ <b>연휴 전 출고 마감:</b> <span style="color:#166534; font-weight:900;">{html_lib.escape(hol_deadline)}</span>
                                </div>
                                <div style="background:#ffffff; padding:12px 16px; border-radius:8px; margin-bottom:10px; border-left:5px solid #dc2626;">
                                    ⏸️ <b>택배 휴무 기간:</b> <span style="color:#b91c1c; font-weight:900;">{html_lib.escape(hol_period)}</span>
                                </div>
                                <div style="background:#ffffff; padding:12px 16px; border-radius:8px; border-left:5px solid #2563eb;">
                                    🚀 <b>순차 발송 재개일:</b> <span style="color:#1e40af; font-weight:900;">{html_lib.escape(hol_resume)}</span>
                                </div>
                            </div>
                            <div style="background:#1e293b; padding:12px 20px; font-size:13px; color:#f8fafc; text-align:center; font-weight:bold;">
                                💡 휴무 기간 중 주문해 주신 건은 발송 재개일 오전에 가장 먼저 검수하여 출고됩니다!
                            </div>
                        </div>
                        <script>
                        function dlHol() {{
                            html2canvas(document.getElementById('holBox'), {{ scale: 2, backgroundColor: '#ffffff' }}).then(canvas => {{
                                const a = document.createElement('a'); a.download = '스마트스토어_연휴배송공지배너.png'; a.href = canvas.toDataURL('image/png'); a.click();
                            }});
                        }}
                        </script>
                    </body></html>
                    """
                    components.html(holiday_banner_html, height=430, scrolling=False)

            else:
                claim_cats = list(CLAIM_DEFENSE_DB.keys())
                def_claim_cat = suggest_claim_cat(G_CAT, G_NAME)
                def_claim_idx = claim_cats.index(def_claim_cat) if def_claim_cat in claim_cats else 0
                with bn_c1:
                    sel_claim_cat = st.selectbox(
                        "판매 상품 카테고리 선택 (사이드바 상품 자동 매칭)",
                        claim_cats,
                        index=def_claim_idx,
                        key=_gk("claim_cat"),
                    )
                    preset_c = CLAIM_DEFENSE_DB[sel_claim_cat]
                    c_idx_key = claim_cats.index(sel_claim_cat)
                    c_title = st.text_input("배너 상단 제목", value=preset_c["title"], key=f"claim_{G_HASH}_{c_idx_key}_title")
                    c_rule1 = st.text_area("✔️ 사전 고지 사항 1 (소재/식품/공정 특성)", value=preset_c["r1"], height=68, key=f"claim_{G_HASH}_{c_idx_key}_r1")
                    c_rule2 = st.text_area("✔️ 사전 고지 사항 2 (측정/외박스/미세마감)", value=preset_c["r2"], height=68, key=f"claim_{G_HASH}_{c_idx_key}_r2")
                    c_rule3 = st.text_area("✔️ 사전 고지 사항 3 (반품 불가/교환 기준)", value=preset_c["r3"], height=68, key=f"claim_{G_HASH}_{c_idx_key}_r3")

                with bn_c2:
                    claim_banner_html = f"""
                    <!DOCTYPE html><html><head><meta charset="utf-8">
                    <script src="https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"></script>
                    <style>
                        body {{ margin:0; padding:0; font-family:'Malgun Gothic',sans-serif; background:transparent; }}
                        .dl-bar {{ width:100%; background:#334155; color:#fff; border:none; padding:15px; border-radius:8px; font-size:16px; font-weight:900; cursor:pointer; margin-bottom:12px; }}
                    </style></head>
                    <body>
                        <button class="dl-bar" onclick="dlClaim()">📸 억지 반품·클레임 방어용 '구매 전 필독 배너' PNG 다운로드</button>
                        <div id="claimBox" style="background:#ffffff; border:3px solid #475569; border-radius:12px; overflow:hidden; max-width:680px; margin:0 auto;">
                            <div style="background:#334155; color:#ffffff; padding:16px 22px; text-align:center;">
                                <div style="font-size:12px; color:#facc15; font-weight:900; margin-bottom:4px;">QUALITY &amp; RETURN POLICY CHECKLIST</div>
                                <div style="font-size:20px; font-weight:900;">🛡️ 구매 전 반드시 확인해 주세요! ({html_lib.escape(c_title)})</div>
                            </div>
                            <div style="padding:20px 24px; font-size:14px; color:#1e293b; line-height:1.75; background:#f8fafc;">
                                <div style="background:#ffffff; padding:12px 16px; border-radius:8px; border:1px solid #cbd5e1; margin-bottom:10px;">
                                    📌 <b>1.</b> {html_lib.escape(c_rule1)}
                                </div>
                                <div style="background:#ffffff; padding:12px 16px; border-radius:8px; border:1px solid #cbd5e1; margin-bottom:10px;">
                                    📌 <b>2.</b> {html_lib.escape(c_rule2)}
                                </div>
                                <div style="background:#fff1f2; padding:12px 16px; border-radius:8px; border:1px solid #fecdd3; color:#9f1239; font-weight:bold;">
                                    ⚠️ <b>3.</b> {html_lib.escape(c_rule3)}
                                </div>
                            </div>
                            <div style="background:#f1f5f9; padding:10px 20px; font-size:12px; color:#475569; text-align:center;">
                                위 내용은 전자상거래법 및 소비자분쟁해결기준에 의거하여 사전 고지된 안내입니다.
                            </div>
                        </div>
                        <script>
                        function dlClaim() {{
                            html2canvas(document.getElementById('claimBox'), {{ scale: 2, backgroundColor: '#ffffff' }}).then(canvas => {{
                                const a = document.createElement('a'); a.download = '상세페이지_클레임방어_필독배너.png'; a.href = canvas.toDataURL('image/png'); a.click();
                            }});
                        }}
                        </script>
                    </body></html>
                    """
                    components.html(claim_banner_html, height=460, scrolling=False)

        with sub_mk4:
            st.subheader("🚀 블로그 매거진 목차 박스 · SEO 상품명 · 검색 태그 10개 · 저품질 신호등 검사기")

            def _seo_clean_title(title_txt):
                cleaned = re.sub(r"\[.*?\]|\(.*?\)|★|☆|♥|♡|/|_|!|\+|~|-", " ", str(title_txt or ""))
                noise_words = list(LEGAL_RISK_DICT.keys()) + [
                    "당일발송", "당일배송", "무료배송", "특가", "할인", "세일",
                    "최저가", "인기", "추천", "주문폭주", "정품", "1+1",
                ]
                for bw in noise_words:
                    cleaned = cleaned.replace(bw, " ")
                toks = []
                for tk in cleaned.split():
                    if len(tk) >= 1 and tk not in toks:
                        toks.append(tk)
                return toks, " ".join(toks)

            def _build_seo_defaults(p_title, p_memo, cat_name, b_mode, facts_d):
                toks, _ = _seo_clean_title(p_title)
                low_t = f"{p_title} {p_memo}".lower()
                spec_parts = []
                if facts_d.get("volume"):
                    spec_parts.append(facts_d["volume"].replace(" ", ""))
                if facts_d.get("origin"):
                    spec_parts.append(facts_d["origin"])
                if facts_d.get("cutoff"):
                    m_c = re.search(r"(\d{1,2})시", facts_d["cutoff"])
                    spec_parts.append(f"{m_c.group(1)}시당일출고" if m_c else "당일출고확인")
                if facts_d.get("shelf_life"):
                    m_s = re.search(r"([0-9]+\s*(?:년|개월|일))", facts_d["shelf_life"])
                    if m_s:
                        spec_parts.append(f"소비기한{m_s.group(1).replace(' ', '')}")
                if b_mode == "double":
                    spec_parts.append("2세트구성")
                elif b_mode == "combo":
                    spec_parts.append("2종조합세트")

                if cat_name == "가공식품 · 오일/통조림 조합세트":
                    m_list = []
                    if "올리브" in low_t:
                        m_list.append("올리브유선물세트")
                    elif "아보카도" in low_t or "아보" in low_t:
                        m_list.append("아보카도오일세트")
                    else:
                        m_list.append("식용유선물세트")
                    m_list.extend(["런천미트선물세트" if "런천미트" in low_t else "통조림선물세트", "식품선물세트"])
                    sub_s = "명절선물세트, 집들이선물, 홈쿡필수템, 자취생식료품, 실속선물세트"
                    if not spec_parts:
                        spec_parts = ["2종조합세트", "실온보관확인"]
                    fb_tags = ["식품선물세트", "명절선물", "집들이선물", "홈쿡필수템"]
                elif cat_name == "일반식품 · 오일류":
                    if "올리브" in low_t:
                        m_list = ["올리브오일", "올리브유", "올리브유선물세트"]
                    elif "아보카도" in low_t or "아보" in low_t:
                        m_list = ["아보카도오일", "아보오일", "요리용오일"]
                    elif "참기름" in low_t:
                        m_list = ["참기름", "고소한참기름", "참기름선물세트"]
                    elif "들기름" in low_t:
                        m_list = ["들기름", "요리용들기름", "들기름선물세트"]
                    else:
                        m_list = ["요리용오일", "식용유", "오일선물세트"]
                    sub_s = "홈쿡필수템, 샐러드오일, 집들이선물, 명절선물세트, 일상요리"
                    if len(spec_parts) < 2:
                        spec_parts.append("서늘한곳보관")
                    fb_tags = ["홈쿡필수템", "요리용오일", "집들이선물", "식료품선물"]
                elif "가공식품" in cat_name:
                    if "런천미트" in low_t:
                        m_list = ["런천미트", "런천미트선물세트", "통조림햄"]
                    elif "참치" in low_t:
                        m_list = ["참치캔", "참치선물세트", "통조림반찬"]
                    elif "라면" in low_t:
                        m_list = ["라면세트", "자취생라면", "간편식라면"]
                    elif "만두" in low_t:
                        m_list = ["냉동만두", "간편식만두", "집밥반찬"]
                    else:
                        m_list = ["가공식품", "간편식반찬", "통조림세트"]
                    sub_s = "집밥반찬, 자취생식료품, 캠핑반찬, 도시락반찬, 선물세트추천"
                    if len(spec_parts) < 2:
                        spec_parts.append("실온보관")
                    fb_tags = ["집밥반찬", "자취생식료품", "선물세트추천", "실속쟁임템"]
                elif "일반식품" in cat_name:
                    base_m = toks[:2] if toks else ["식품선물세트"]
                    m_list = base_m + ["식품선물세트"]
                    sub_s = "간식추천, 가족선물, 명절선물세트, 집들이선물, 실속구성"
                    if not spec_parts:
                        spec_parts = ["선물구성", "상세라벨확인"]
                    fb_tags = ["식품선물", "집들이선물", "명절선물", "간식추천"]
                elif cat_name == "캠핑·피크닉·레저":
                    m_list = ["감성캠핑용품", "피크닉용품", toks[0] if toks else "캠핑장비"]
                    sub_s = "차박캠핑, 캠핑초보장비, 베란다홈캠핑, 감성피크닉, 주말나들이"
                    if not spec_parts:
                        spec_parts = ["간편휴대", "야외겸용", "파우치확인"]
                    fb_tags = ["감성캠핑", "캠핑초보", "피크닉템", "차박필수템"]
                elif cat_name == "소형가전·디지털·차량용":
                    m_list = [toks[0] if toks else "소형가전", "데일리실용템", "생활소형가전"]
                    sub_s = "자취방필수템, 사무실필수템, 차량용품추천, 직장인선물, 계절가전"
                    if not spec_parts:
                        spec_parts = ["간편사용", "KC인증확인"]
                    fb_tags = ["자취방필수템", "사무실필수템", "실용적인선물", "생활가전"]
                elif cat_name == "생활·수납·인테리어·시즌소품":
                    m_list = [toks[0] if toks else "생활용품", "인테리어소품", "수납정리템"]
                    sub_s = "집꾸미기, 원룸수납, 집들이선물, 시즌인테리어, 정리정돈"
                    if not spec_parts:
                        spec_parts = ["깔끔디자인", "공간활용"]
                    fb_tags = ["집꾸미기", "원룸수납", "집들이선물", "실용적인선물"]
                else:
                    m_list = (toks[:2] if toks else ["추천상품"]) + ["실용생활용품"]
                    sub_s = "생활필수템, 가성비아이템, 선물추천, 데일리템, 실용적인선물"
                    if not spec_parts:
                        spec_parts = ["실용구성", "상세규격확인"]
                    fb_tags = ["생활필수템", "가성비선물", "센스있는선물", "실용적인선물"]

                uniq_m = []
                for x in m_list:
                    if x and x not in uniq_m:
                        uniq_m.append(x)
                uniq_sp = []
                for x in spec_parts:
                    if x and x not in uniq_sp:
                        uniq_sp.append(x)

                return {
                    "title": p_title,
                    "main_kw": ", ".join(uniq_m[:3]),
                    "sub_kw": sub_s,
                    "spec_kw": ", ".join(uniq_sp[:4]),
                    "fb_tags": fb_tags,
                    "ai_title": "",
                    "ai_body": "",
                    "source": "rule",
                }

            seo_store = st.session_state.setdefault("seo_tab_drafts", {})
            seo_vers = st.session_state.setdefault("seo_tab_vers", {})
            if G_SIG not in seo_store:
                seo_store[G_SIG] = _build_seo_defaults(G_NAME, G_MEMO, G_CAT, G_BUNDLE, G_FACTS)
                seo_vers[G_SIG] = 0

            cur_seo = seo_store[G_SIG]
            seo_ver = seo_vers[G_SIG]

            if "seo_flash" in st.session_state:
                s_lvl, s_msg = st.session_state.pop("seo_flash")
                if s_lvl == "success":
                    st.success(s_msg)
                elif s_lvl == "error":
                    st.error(s_msg)
                else:
                    st.warning(s_msg)

            fact_chips = [f"상품: `{G_SHORT_NAME}`", f"카테고리: `{G_CAT}`", f"구성: `{G_BUNDLE_LBL}`"]
            if G_FACTS.get("volume"):
                fact_chips.append(f"용량: `{G_FACTS['volume']}`")
            if G_FACTS.get("cutoff"):
                fact_chips.append(f"출고: `{G_FACTS['cutoff']}`")
            if G_FACTS.get("shelf_life"):
                fact_chips.append(f"소비기한: `{G_FACTS['shelf_life']}`")
            st.caption("🔄 **사이드바 전역 연동:** " + " · ".join(fact_chips) + f" · 현재 키워드 상태: `{'✨ Gemini 맞춤' if cur_seo.get('source') == 'gemini' else '⚡ 자동 규칙 초안'}`")

            seo_btn_c1, seo_btn_c2 = st.columns([1.2, 1.0])
            with seo_btn_c1:
                seo_ai_clicked = st.button("✨ Gemini로 이 상품 키워드·원고 맞춤 생성", type="primary", use_container_width=True, key=f"seo_ai_btn_{G_HASH}")
            with seo_btn_c2:
                seo_rst_clicked = st.button("↺ 시트 기준 키워드 초기화", use_container_width=True, key=f"seo_rst_btn_{G_HASH}")

            if G_MIN_P > 0:
                st.warning(f"⚠️ **판매준수가 주의:** 이 상품의 준수가는 **{G_MIN_P:,}원**입니다. 원고나 쿠폰 안내에 준수가 미만 가격이나 `최저가` 단정 표현을 적지 마세요.")
            if "식품" in G_CAT:
                st.warning("🥫 **식품류 홍보 주의:** 일반식품 글에 `혈관`, `콜레스테롤`, `다이어트`, `면역력` 같은 기능성 표현을 쓰지 마시고, 맛·향·요리 활용·선물 구성 위주로 작성하세요. 또한 브랜드 이미지 사용 허가 여부를 꼭 확인하세요.")
            if G_BUNDLE == "double":
                st.info("📦 **동일 제품 2세트 안내:** 무료증정 행사가 아니라면 `1+1` 대신 **`2세트 구성` / `총 수량`**으로 표기하는 편이 일반적으로 안전합니다.")
            elif G_BUNDLE == "combo":
                st.info("🎁 **조합 세트 안내:** 블로그·상세 작성 시 두 제품의 용량·원재료·알레르기·합포장/개별발송 여부를 각각 구분해 안내하세요.")

            sc1, sc2 = st.columns([1.05, 1.35], gap="large")
            with sc1:
                raw_wholesale_title = st.text_input(
                    "도매처 원본 상품명 (지재권·식품 금지어 자동 스캔 대상)",
                    value=str(cur_seo["title"]),
                    key=f"seo_{G_HASH}_v{seo_ver}_title",
                )
                target_main_kw = st.text_input(
                    "핵심 타겟 키워드 (쉼표 구분)",
                    value=str(cur_seo["main_kw"]),
                    key=f"seo_{G_HASH}_v{seo_ver}_mainkw",
                )
                target_sub_kw = st.text_input(
                    "용도 / 타겟층 수식어 (검색 태그 자동 반영)",
                    value=str(cur_seo["sub_kw"]),
                    key=f"seo_{G_HASH}_v{seo_ver}_subkw",
                )
                spec_kw = st.text_input(
                    "핵심 스펙 / 특징 단어",
                    value=str(cur_seo["spec_kw"]),
                    key=f"seo_{G_HASH}_v{seo_ver}_speckw",
                )
                cur_seo["title"] = raw_wholesale_title
                cur_seo["main_kw"] = target_main_kw
                cur_seo["sub_kw"] = target_sub_kw
                cur_seo["spec_kw"] = spec_kw

                post_tone = st.radio(
                    "📝 생성할 블로그/카페 홍보 원고 스타일",
                    ["① 블로그 내돈내산·실사용 추천 후기톤", "② 블로그 정보성 꼼꼼 비교·분석톤", "③ 네이버 카페 회원 전용 공동구매·특가 공지톤"],
                    key=f"seo_{G_HASH}_tone",
                )

                combined_check_text = f"{raw_wholesale_title} {target_main_kw} {target_sub_kw} {spec_kw}"
                found_risks = [f"- ❌ **`{bw}`** ({rs}) ➡️ 권장 대체어: **`{alt}`**" for bw, (rs, alt) in LEGAL_RISK_DICT.items() if bw in combined_check_text]
                if found_risks:
                    st.error("🚨 **[지재권·법적 금지어 경보]** 상표권 침해 또는 식품·의료광고 위반 위험 단어가 감지되었습니다!\n\n" + "\n".join(found_risks))
                else:
                    st.success("🛡️ **[지재권·법적 금지어 통과]** 사전 등록된 상표권 침해 및 식품표시광고법·의료기기법 금지어가 감지되지 않았습니다.")

            if seo_rst_clicked:
                seo_store[G_SIG] = _build_seo_defaults(G_NAME, G_MEMO, G_CAT, G_BUNDLE, G_FACTS)
                seo_vers[G_SIG] = seo_ver + 1
                st.session_state["seo_flash"] = ("success", "시트 상품·카테고리 기준 키워드로 초기화했습니다.")
                st.rerun()

            if seo_ai_clicked:
                seo_api_key = _get_secret("GEMINI_API_KEY")
                if not seo_api_key:
                    st.session_state["seo_flash"] = ("warning", "Gemini API 키가 없습니다. 4번 메뉴 1번 탭 설정창 또는 Streamlit Secrets에 `GEMINI_API_KEY`를 등록하세요.")
                    st.rerun()
                seo_secret_model = _get_secret("GEMINI_MODEL")
                dead_models = st.session_state.setdefault("mk1_dead_models", set())
                m_hash = hashlib.md5(seo_api_key.encode()).hexdigest()[:8]
                cached_m = st.session_state.get("mk1_gemini_models_v5", {})
                m_list = [m for m in cached_m.get(m_hash, []) if m not in dead_models]
                with st.spinner("Gemini가 선택한 상품에 맞춘 키워드와 블로그 초안을 작성 중입니다..."):
                    if not m_list:
                        found_m, m_err = fetch_available_gemini_models(seo_api_key, prefer_lite=True)
                        if m_err or not found_m:
                            st.session_state["seo_flash"] = ("error", m_err or "사용 가능한 Gemini 모델을 찾지 못했습니다.")
                            st.rerun()
                        cached_m[m_hash] = found_m
                        st.session_state["mk1_gemini_models_v5"] = cached_m
                        m_list = [m for m in found_m if m not in dead_models]

                    try_ms = _pick_fallback_models(seo_secret_model, m_list, dead_models, prefer_lite=True, max_tries=4)
                    safe_memo_seo = _sanitize_memo_for_prompt(G_MEMO)
                    banned_seo = ", ".join(LEGAL_RISK_DICT.keys())
                    seo_prompt = f"""
너는 한국 스마트스토어·블로그 마케터다. 아래 상품 정보에 딱 맞는 SEO 키워드와 홍보 초안을 순수 JSON 객체 하나만 반환해라.
- 상품명: {raw_wholesale_title}
- 감지 카테고리: {G_CAT}
- 세트 유형: {G_BUNDLE_LBL}
- 판매가: {G_S_PRICE:,}원
- 판매준수가: {f"{G_MIN_P:,}원" if G_MIN_P > 0 else "없음"}
- 출고 마감: {G_FACTS.get("cutoff") or "미확인"}
- 참고 메모: {safe_memo_seo or "없음"}
- 원고 스타일: {post_tone}

[절대 준수]
1. 금지어({banned_seo}) 사용 금지. 일반식품이면 기능성·질병 표현 금지(맛·향·요리 활용·선물 구성만).
2. 없는 스펙 지어내지 마. 판매준수가 있으면 "최저가"·과도한 할인 문구 금지.
3. 동일 제품 2세트면 `1+1` 대신 `2세트 구성` 사용. 조합 세트면 두 구성품 정보를 섞지 말고 함께 쓰는 세트 활용으로 설명.
4. 순수 JSON만 반환:
{{"main_kw": "핵심키워드1, 핵심키워드2, 핵심키워드3", "sub_kw": "용도수식어1, 용도수식어2, 용도수식어3, 용도수식어4, 용도수식어5", "spec_kw": "스펙특징1, 스펙특징2, 스펙특징3", "blog_title": "추천 블로그 제목", "blog_body": "3~4문단 간결한 본문 초안 (줄바꿈 포함, URL/해시태그 제외)"}}
""".strip()
                    ai_ok, last_err, used_m = False, "", ""
                    for cm in try_ms:
                        try:
                            resp = requests.post(
                                f"https://generativelanguage.googleapis.com/v1beta/models/{cm}:generateContent",
                                headers={"x-goog-api-key": seo_api_key, "Content-Type": "application/json"},
                                json={
                                    "contents": [{"parts": [{"text": seo_prompt}]}],
                                    "generationConfig": {"temperature": 0.4, "responseMimeType": "application/json"},
                                },
                                timeout=(10, 35),
                            )
                            if resp.status_code == 404:
                                dead_models.add(cm)
                                last_err = f"{cm}: 404"
                                continue
                            if resp.status_code != 200:
                                last_err = f"{cm}: HTTP {resp.status_code}"
                                continue
                            cands = resp.json().get("candidates", [])
                            raw_txt = "".join([p.get("text", "") for p in cands[0].get("content", {}).get("parts", [])]).strip() if cands else ""
                            raw_txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_txt, flags=re.IGNORECASE).strip()
                            try:
                                parsed_s = json.loads(raw_txt)
                            except json.JSONDecodeError:
                                m_obj = re.search(r"\{[\s\S]*\}", raw_txt)
                                parsed_s = json.loads(m_obj.group(0)) if m_obj else {}
                            if isinstance(parsed_s, dict) and (parsed_s.get("main_kw") or parsed_s.get("blog_body")):
                                if parsed_s.get("main_kw"):
                                    cur_seo["main_kw"] = str(parsed_s["main_kw"]).strip()
                                if parsed_s.get("sub_kw"):
                                    cur_seo["sub_kw"] = str(parsed_s["sub_kw"]).strip()
                                if parsed_s.get("spec_kw"):
                                    cur_seo["spec_kw"] = str(parsed_s["spec_kw"]).strip()
                                cur_seo["ai_title"] = str(parsed_s.get("blog_title", "")).strip()
                                cur_seo["ai_body"] = str(parsed_s.get("blog_body", "")).strip()
                                cur_seo["source"] = "gemini"
                                seo_vers[G_SIG] = seo_ver + 1
                                ai_ok, used_m = True, cm
                                break
                            last_err = f"{cm}: JSON 파싱 실패"
                        except Exception as ex:
                            last_err = f"{cm}: {type(ex).__name__}"
                            continue

                    if ai_ok:
                        st.session_state["seo_flash"] = ("success", f"✨ Gemini({used_m})가 `{raw_wholesale_title}` 맞춤 키워드·원고를 반영했습니다.")
                    else:
                        st.session_state["seo_flash"] = ("error", f"Gemini 호출 실패 ({last_err}) — 아래 자동 규칙 초안을 먼저 활용하세요.")
                    st.rerun()

            base_tokens, clean_core_name = _seo_clean_title(raw_wholesale_title)
            main_kws = [k.strip() for k in target_main_kw.split(",") if k.strip()]
            sub_kws = [k.strip() for k in target_sub_kw.split(",") if k.strip()]
            spec_kws = [k.strip() for k in spec_kw.split(",") if k.strip()]

            m1_k = main_kws[0] if len(main_kws) > 0 else "인기상품"
            m2_k = main_kws[1] if len(main_kws) > 1 else ""
            s1_k = sub_kws[0] if len(sub_kws) > 0 else "일상활용"
            s2_k = sub_kws[1] if len(sub_kws) > 1 else ""
            sp1_k = spec_kws[0] if len(spec_kws) > 0 else "실속구성"
            sp2_k = spec_kws[1] if len(spec_kws) > 1 else ""

            seo_candidates = [
                f"{m1_k} {clean_core_name} {s1_k} {sp1_k} {sp2_k}".strip(),
                f"{s1_k} {s2_k} {clean_core_name} {m1_k} {sp1_k}".strip(),
                f"{sp1_k} {clean_core_name} {m1_k} {m2_k} {s1_k}".strip(),
                f"{clean_core_name} {m1_k} {s1_k} {s2_k} {sp1_k}".strip(),
                f"{m1_k} {m2_k} {sp1_k} {clean_core_name} {s1_k}".strip(),
            ]
            final_seo_list = []
            for cand in seo_candidates:
                uniq_w = [w for i, w in enumerate(cand.split()) if w not in cand.split()[:i]]
                joined = " ".join(uniq_w)[:48]
                final_seo_list.append(f"{joined} ({len(joined)}자)")
            seo_names_block = "\n".join([f"{i+1}. {name}" for i, name in enumerate(final_seo_list)])

            fb_pool = cur_seo.get("fb_tags", ["생활필수템", "가성비선물", "실용적인선물"])
            tag10_pool = sub_kws + main_kws + spec_kws + [f"{tk}추천" for tk in base_tokens[:3]] + fb_pool
            store_tags_10 = []
            for item_t in tag10_pool:
                clean_t = re.sub(r"[^가-힣a-zA-Z0-9]", "", item_t)
                if clean_t and clean_t not in store_tags_10 and len(clean_t) <= 12:
                    store_tags_10.append(clean_t)
                if len(store_tags_10) == 10:
                    break
            store_tags_comma_str = ",".join(store_tags_10)

            all_tag_seeds = base_tokens + main_kws + sub_kws + spec_kws + ["스마트스토어추천", fb_pool[0] if fb_pool else "추천템"]
            hashtags = []
            for tg in all_tag_seeds:
                clean_tg = re.sub(r"\s+", "", tg)
                if clean_tg and f"#{clean_tg}" not in hashtags:
                    hashtags.append(f"#{clean_tg}")
            hashtag_str = " ".join(hashtags[:15])

            price_label = f"{G_S_PRICE:,}원" if G_MIN_P > 0 else f"{G_S_PRICE:,}원 판매가"

            if cur_seo.get("ai_body"):
                ai_t = cur_seo.get("ai_title") or f"{m1_k} 고민 끝! {clean_core_name} 정리"
                blog_draft = f"[추천 타이틀] {ai_t}\n\n{cur_seo['ai_body']}\n\n👉 공식 스마트스토어({price_label}): {G_S_URL}\n\n{hashtag_str}"
            elif "식품" in G_CAT:
                if "①" in post_tone:
                    blog_draft = f"[추천 타이틀] {m1_k} 어떤 걸 고를까? {clean_core_name} 구성 정리 🍽️\n\n안녕하세요! {s1_k} 준비하면서 여러 구성을 비교해 봤는데, 용량과 보관 편의성을 함께 따져보니 '{clean_core_name}' 구성이 가장 무난하더라고요.\n\n📌 [구성에서 눈에 띄는 포인트 3가지]\n1️⃣ {sp1_k} 구성이라 가정용 보관이나 {s2_k} 용도로 나눠 쓰기 편합니다.\n2️⃣ {sp2_k} 특성 덕분에 일상 집밥 요리나 선물용으로 두루 활용하기 좋아요.\n3️⃣ 구매 전 상세페이지의 원재료·알레르기·소비기한 표기를 확인해 두시면 안심됩니다.\n\n👉 공식 스마트스토어({price_label}): {G_S_URL}\n\n{hashtag_str}"
                elif "②" in post_tone:
                    blog_draft = f"[추천 타이틀] {m1_k} 구매 전 체크리스트! ({clean_core_name} 구성 분석) 📊\n\n🔍 [고르기 전 확인하면 좋은 3가지 기준]\n✔️ 체크 1. 용량과 구성: '{sp1_k}' 기준으로 실제 필요한 수량인지 비교해 보세요.\n✔️ 체크 2. 보관법·소비기한: '{sp2_k}' 여부와 개봉 후 보관 방법을 확인하세요.\n✔️ 체크 3. 원재료·알레르기·출고: 라벨 표기사항과 출고 일정({G_CUTOFF})을 체크하면 깔끔합니다.\n\n👉 공식 판매처 상세페이지 바로가기: {G_S_URL}\n\n{hashtag_str}"
                else:
                    blog_draft = f"📢 [카페 회원 안내] {clean_core_name} 구성 정보 정리\n\n• 상품명: {clean_core_name} ({sp1_k} / {sp2_k})\n• 안내 판매가: {price_label}\n• 출고 안내: {G_CUTOFF}\n• 확인사항: 원재료·알레르기·소비기한은 상세페이지 고시 참고\n\n👉 네이버 스마트스토어 바로가기: {G_S_URL}\n\n{hashtag_str}"
            elif G_CAT == "캠핑·피크닉·레저":
                if "①" in post_tone:
                    blog_draft = f"[추천 타이틀] {m1_k} 고민 끝! {clean_core_name} 실사용 솔직 정리 ✨\n\n안녕하세요! 요즘 {s1_k} 준비하면서 여러 제품을 비교해 봤는데요. 휴대가 불편한 저가형 대신 실속 구성인 '{clean_core_name}'을 정리해 봅니다!\n\n📌 [눈에 띄는 장점 3가지]\n1️⃣ {sp1_k} 특징으로 야외 이동과 정리가 한결 편합니다.\n2️⃣ {sp2_k} 구성이라 {s2_k} 용도로도 두루 활용할 수 있어요.\n3️⃣ 구매 전 규격·무게·사용 후 반품 기준만 체크하시면 만족도가 높습니다.\n\n👉 공식 스마트스토어({price_label}): {G_S_URL}\n\n{hashtag_str}"
                elif "②" in post_tone:
                    blog_draft = f"[추천 타이틀] {m1_k} 실패 없이 고르는 법! ({clean_core_name} 비교 분석) 📊\n\n🔍 [구매 전 확인해야 할 3대 기준]\n✔️ 체크 1. 소재와 내구성: '{sp1_k}' 사양과 하중·규격을 꼭 확인하세요.\n✔️ 체크 2. 휴대성과 구성품: '{sp2_k}' 포함 여부를 비교해 추가 지출을 줄이세요.\n✔️ 체크 3. 출고 & 반품 기준: 출고 일정({G_CUTOFF}) 및 야외 사용 전 검수 안내를 체크하세요.\n\n👉 공식 판매처 상세페이지 바로가기: {G_S_URL}\n\n{hashtag_str}"
                else:
                    blog_draft = f"📢 [카페 회원 안내] {clean_core_name} 구성 안내 🔥\n\n• 상품명: {clean_core_name} ({sp1_k} / {sp2_k})\n• 안내 판매가: {price_label}\n• 출고 안내: {G_CUTOFF}\n\n👉 네이버 스마트스토어 바로가기: {G_S_URL}\n\n{hashtag_str}"
            else:
                if "①" in post_tone:
                    blog_draft = f"[추천 타이틀] {m1_k} 고민 중이라면? {clean_core_name} 핵심 정리 ✨\n\n안녕하세요! {s1_k} 용도로 쓸 만한 제품을 찾다가 구성이 깔끔한 '{clean_core_name}'을 정리해 봤습니다.\n\n📌 [핵심 포인트 3가지]\n1️⃣ {sp1_k} 사양으로 일상·{s2_k} 환경에서 무난하게 활용하기 좋습니다.\n2️⃣ {sp2_k} 구성을 갖추고 있어 별도 준비 부담을 줄여줍니다.\n3️⃣ 상세페이지의 규격·인증·교환 기준을 미리 확인하시면 선택이 쉬워집니다.\n\n👉 공식 스마트스토어({price_label}): {G_S_URL}\n\n{hashtag_str}"
                elif "②" in post_tone:
                    blog_draft = f"[추천 타이틀] {m1_k} 고를 때 확인할 3가지! ({clean_core_name} 분석) 📊\n\n🔍 [구매 전 필수 체크]\n✔️ 체크 1. 사양·규격: '{sp1_k}' 기준으로 사용 공간에 맞는지 확인하세요.\n✔️ 체크 2. 구성품·관리: '{sp2_k}' 포함 여부와 관리·주의사항을 체크하세요.\n✔️ 체크 3. 출고 & 교환: 출고 일정({G_CUTOFF})과 초기 불량 교환 절차를 확인하세요.\n\n👉 공식 판매처 상세페이지 바로가기: {G_S_URL}\n\n{hashtag_str}"
                else:
                    blog_draft = f"📢 [카페 회원 안내] {clean_core_name} 구성 정보\n\n• 상품명: {clean_core_name} ({sp1_k} / {sp2_k})\n• 안내 판매가: {price_label}\n• 출고 안내: {G_CUTOFF}\n\n👉 네이버 스마트스토어 바로가기: {G_S_URL}\n\n{hashtag_str}"

            with sc2:
                render_copy_box("🏷️ 1. SEO 추천 상품명 5가지 (금지어·특수문자·중복단어 제거 완료)", seo_names_block, "seo_names", "#1e3a8a", 185)
                render_copy_box(
                    "🔖 2. 스마트스토어 [검색어 태그 10개] 원클릭 복사",
                    store_tags_comma_str, "store_tag10", "#6d28d9", 125,
                    display_text=f"📌 생성된 10대 검색태그 (쉼표 구분): {store_tags_comma_str}"
                )
                render_copy_box("📝 3. 블로그·카페 맞춤형 포스팅 원고 & 해시태그 15개", blog_draft, "blog_draft", "#03c75a", 280)

            st.markdown("---")
            st.markdown("#### 📑 [블로그 체류시간 상승] 포스팅 상단 삽입용 '매거진 목차 & 3줄 요약 박스' 복사기")
            esc_m1 = html_lib.escape(m1_k)
            esc_sp1 = html_lib.escape(sp1_k)
            esc_sp2 = html_lib.escape(sp2_k)
            esc_core = html_lib.escape(clean_core_name)
            esc_p_lbl = html_lib.escape(price_label)
            if "식품" in G_CAT:
                toc_l2 = f"<div><b>2️⃣ 활용·보관:</b> {esc_sp2} 특성 중심 활용법과 원재료·알레르기·소비기한 체크 안내</div>"
            else:
                toc_l2 = f"<div><b>2️⃣ 핵심 장점:</b> 실사용 기준 편의성과 {esc_sp2} 구성 및 구매 전 확인 포인트 정리</div>"
            toc_l3 = f"<div><b>3️⃣ 구매·출고:</b> 공식 스마트스토어 <b>{esc_p_lbl}</b> 및 출고 기준({html_lib.escape(G_CUTOFF)}) 안내</div>"
            toc_html_box = f"""
            <!DOCTYPE html><html><head><meta charset="utf-8"></head>
            <body style="margin:0;font-family:'Malgun Gothic',sans-serif;">
                <button onclick="cpToc()" style="background:#0f172a;color:#fff;border:none;padding:12px 20px;border-radius:8px;font-size:14px;font-weight:900;cursor:pointer;margin-bottom:8px;">
                    📋 블로그 상단용 '매거진 목차 &amp; 3줄 요약 표' 서식 복사하기 (클릭 후 본문 맨 위에 Ctrl+V)
                </button>
                <span id="tocToast" style="display:none;color:#16a34a;font-weight:bold;font-size:13px;margin-left:10px;">✅ 복사 완료! 블로그 글 맨 위에 Ctrl+V 하세요!</span>
                <div id="tocArea">
                    <table width="100%" style="max-width:620px;border-collapse:collapse;border:2px solid #1e293b;border-radius:10px;background:#f8fafc;font-family:'Malgun Gothic',sans-serif;">
                        <tr bgcolor="#1e293b">
                            <td style="padding:12px 18px;color:#ffffff;font-size:14px;font-weight:900;">
                                📌 바쁜 분들을 위한 오늘 포스팅 3줄 핵심 요약 &amp; 목차 (INDEX)
                            </td>
                        </tr>
                        <tr>
                            <td style="padding:16px 20px;font-size:13.5px;color:#1e293b;line-height:1.85;background:#ffffff;">
                                <div><b>1️⃣ 선정 이유:</b> {esc_m1} 중 {esc_sp1} 구성으로 눈여겨본 <b>{esc_core}</b> 정리</div>
                                {toc_l2}
                                {toc_l3}
                            </td>
                        </tr>
                    </table>
                </div>
                <script>
                function cpToc() {{
                    const r = document.createRange(); r.selectNode(document.getElementById('tocArea'));
                    const s = window.getSelection(); s.removeAllRanges(); s.addRange(r);
                    document.execCommand('copy'); s.removeAllRanges();
                    document.getElementById('tocToast').style.display='inline';
                }}
                </script>
            </body></html>
            """
            components.html(toc_html_box, height=220, scrolling=False)

            st.markdown("---")
            st.markdown("#### 🚦 [블로그 검색 누락 방지] 원고 글자수 · 키워드 반복 밀도 · 스팸·법적 금칙어 신호등 검사기")
            draft_chk_hash = hashlib.md5(blog_draft.encode()).hexdigest()[:6]
            chk_draft_input = st.text_area(
                "점검할 블로그 본문 원고 입력 (상품·키워드·스타일 변경 시 자동 갱신)",
                value=blog_draft,
                height=140,
                key=f"seo_chk_{G_HASH}_v{seo_ver}_{draft_chk_hash}",
            )
            char_no_space = len(re.sub(r"\s+", "", chk_draft_input))
            kw_repeat_cnt = chk_draft_input.count(m1_k) if m1_k else 0
            detected_spam = [sw for sw in BLOG_SPAM_WORDS if sw in chk_draft_input.replace(" ", "")]
            draft_legal_hits = [f"`{bw}`({rs} → `{alt}`)" for bw, (rs, alt) in LEGAL_RISK_DICT.items() if bw in chk_draft_input]
            if draft_legal_hits:
                st.error("🚨 **블로그 본문 내 법적 금지어(식품표시광고법·상표권 등) 감지:** " + ", ".join(draft_legal_hits))
            if G_BUNDLE == "double" and "1+1" in chk_draft_input:
                st.warning("⚠️ **`1+1` 표기 감지:** 무료증정 행사가 아니라면 `2세트 구성`으로 바꾸시는 편이 안전합니다.")
            if G_MIN_P > 0 and "최저가" in chk_draft_input:
                st.warning(f"⚠️ **`최저가` 표현 감지:** 판매준수가({G_MIN_P:,}원)가 있는 상품이므로 할인 단정 표현은 조정하세요.")

            d_c1, d_c2, d_c3 = st.columns(3)
            with d_c1:
                if 800 <= char_no_space <= 2200:
                    st.success(f"🟢 **공백 제외 글자수: {char_no_space:,}자 (적정 범위)**")
                else:
                    st.info(f"🟡 **공백 제외 글자수: {char_no_space:,}자** (보통 800~1,500자 권장)")
            with d_c2:
                if 2 <= kw_repeat_cnt <= 8:
                    st.success(f"🟢 **핵심키워드(`{m1_k}`) 반복: {kw_repeat_cnt}회 (안전)**")
                elif kw_repeat_cnt > 8:
                    st.error(f"🔴 **핵심키워드(`{m1_k}`) 과다 반복: {kw_repeat_cnt}회!**")
                else:
                    st.warning(f"🟡 **핵심키워드(`{m1_k}`) 반복: {kw_repeat_cnt}회**")
            with d_c3:
                if detected_spam:
                    st.error(f"🔴 **저품질 위험 단어 감지:** `{', '.join(detected_spam)}`")
                else:
                    st.success("🟢 **상업성 스팸 금칙어: 0개 (안전 통과)**")

        with sub_mk5:
            st.subheader("🔗 블로그·카페 UTM 추적링크 생성기 & ⏰ 타겟별 골든타임 발행 스케줄러")
            st.caption(f"🔄 사이드바 선택 상품 자동 연동: **`{G_SHORT_NAME}`** (분류: `{G_CAT}`)")
            utm_c1, utm_c2 = st.columns([1.0, 1.3], gap="large")
            def_utm_detail = f"p{G_IDX + 1}_{today.strftime('%m%d')}" if G_HAS_PROD else f"post_{today.strftime('%m%d')}"
            with utm_c1:
                base_store_link = st.text_input("내 스마트스토어 상품 원본 URL", value=G_S_URL, key=_gk("utm_base"))
                nt_source = st.selectbox("유입 채널 (nt_source)", ["naver_blog (네이버 블로그)", "naver_cafe (네이버 카페)", "instagram (인스타그램)", "youtube (유튜브)"], key="utm_src_sel")
                nt_medium = st.selectbox("홍보 방식 (nt_medium)", ["infographic_card (인포그래픽배너)", "review_post (내돈내산후기글)", "group_buy (카페공구공지)", "profile_link (프로필링크)"], key="utm_med_sel")
                nt_detail = st.text_input("게시글 구분 별칭 (nt_detail - 영문/숫자 권장)", value=def_utm_detail, key=_gk("utm_detail"))

            src_code = nt_source.split(" ")[0]
            med_code = nt_medium.split(" ")[0]
            clean_base = base_store_link.strip() or "https://smartstore.naver.com/"
            sep = "&" if "?" in clean_base else "?"
            tracked_url = f"{clean_base}{sep}nt_source={src_code}&nt_medium={med_code}&nt_detail={nt_detail.strip()}"

            with utm_c2:
                render_copy_box("🎯 생성된 스마트스토어 유입 추적 전용 URL", tracked_url, "utm_box", "#6d28d9", 180)
                st.info("💡 위 추적 URL을 복사해 [1. 5종 단품 인포그래픽] 탭의 구매 링크 칸에 넣으면 어떤 블로그 글에서 결제가 일어났는지 스마트스토어 통계에 기록됩니다!")

            st.markdown("---")
            st.markdown("#### ⏰ [구매 전환율 참고] 상품 타겟별 블로그·카페 골든타임 예약 발행 스케줄러")
            st.caption("일반적인 소비자 활동 시간대 참고치이며, 실제 유입 통계가 쌓이면 스마트스토어·블로그 통계에 맞춰 조정하세요.")

            if "식품" in G_CAT:
                st.success(f"📌 선택 상품(`{G_CAT}`) 추천 발행 구간: **월~목 오전 09:30~11:30** 또는 **일요일·평일 밤 21:00~23:00** (장보기·명절/집들이 선물 탐색 시간대)")
            elif "캠핑" in G_CAT:
                st.success(f"📌 선택 상품(`{G_CAT}`) 추천 발행 구간: **화~목 오전 07:30~08:30** 또는 **밤 21:00~22:30** (주말 나들이 출발 전 배송 고려)")
            else:
                st.success(f"📌 선택 상품(`{G_CAT}`) 추천 발행 구간: **일요일 저녁~수요일 낮 12:00~13:10** 또는 **밤 21:30~23:30** (모바일 탐색 집중 시간대)")

            golden_schedule_df = pd.DataFrame([
                {
                    "상품 타겟 카테고리": "🥫 식품·오일·통조림·명절/집들이 선물세트",
                    "효율 좋은 요일": "월요일 ~ 목요일 & 일요일 저녁",
                    "골든타임 발행 시간 1": "오전 09:30 ~ 11:30 (오전 장보기/선물 검색)",
                    "골든타임 발행 시간 2": "밤 21:00 ~ 23:00 (저녁 식단·선물 탐색)",
                    "피해야 할 시간": "토요일 오후 ~ 저녁",
                },
                {
                    "상품 타겟 카테고리": "⛺ 캠핑·차박·나들이·취미·차량용품",
                    "효율 좋은 요일": "화요일 ~ 목요일 (주말 출발 전 배송 고려)",
                    "골든타임 발행 시간 1": "오전 07:30 ~ 08:30 (직장인 출근길 검색)",
                    "골든타임 발행 시간 2": "밤 21:00 ~ 22:30 (퇴근 후 주말 장비 검색)",
                    "피해야 할 시간": "금요일 저녁 ~ 토요일 오후",
                },
                {
                    "상품 타겟 카테고리": "🏠 주방·살림·수납·청소·유아용품 (주부/육아맘 타겟)",
                    "효율 좋은 요일": "월요일 ~ 목요일 오전 & 일요일 밤",
                    "골든타임 발행 시간 1": "오전 09:30 ~ 11:30 (오전 살림/카페 탐색)",
                    "골든타임 발행 시간 2": "밤 22:00 ~ 23:30 (야간 모바일 쇼핑)",
                    "피해야 할 시간": "평일 16:00 ~ 20:00 (하원·저녁 준비 시간)",
                },
                {
                    "상품 타겟 카테고리": "🎁 기념일·시즌 선물·자취생 원룸 소형가전 (2030 타겟)",
                    "효율 좋은 요일": "일요일 저녁 ~ 수요일",
                    "골든타임 발행 시간 1": "낮 12:00 ~ 13:10 (점심시간 모바일 검색)",
                    "골든타임 발행 시간 2": "밤 21:30 ~ 00:30 (야간 모바일 쇼핑)",
                    "피해야 할 시간": "금요일·토요일 밤 (외출/모임 시간대)",
                },
            ])
            st.dataframe(golden_schedule_df, use_container_width=True, hide_index=True)
            # ==================================================================================
    # MENU 5: 💰 장부·묶음세트스튜디오·세무체크
    # ==================================================================================
    elif main_menu == "💰 5. 장부·묶음세트스튜디오·세무체크":
        sub_f1, sub_f2, sub_f_tier, sub_f_bundle, sub_f3, sub_f4, sub_f5 = st.tabs([
            "💎 1. 실시간 수익장부 & 랭킹",
            "🗓️ 2. 월별 정산 마감 & 세무 체크",
            "👑 3. 스토어 등급 상승 진단기",
            "🎁 4. 나만의 묶음세트 기획 스튜디오",
            "🚨 5. 개별배송 함정 · 추가상품",
            "🏷️ 6. 심리가격 · 수수료 · 자금 · 세금",
            "📊 7. 구글 시트 원본 보기",
        ])

        col_ym, col_fee_opt, col_extra_exp = st.columns(3)
        with col_ym:
            settlement_ym = st.text_input("🗓️ 정산 기준 연월 (예: 2026-12)", value=today.strftime("%Y-%m"), key="ledger_ym")
        with col_fee_opt:
            ledger_fee_rate = st.number_input(
                "📉 정산 기준 네이버 수수료율 (%)",
                value=float(DEFAULT_FEE_RATE),
                step=0.05,
                format="%.2f",
                min_value=0.0,
                max_value=50.0,
                key="ledger_fee",
            )
        with col_extra_exp:
            extra_fixed_cost = st.number_input("🧾 이번 달 추가 고정 지출 (택배박스/프로그램비 등, 원)", value=0, step=5000, min_value=0, key="ledger_extra_exp")

        ledger_free_ship = st.checkbox(
            "무료배송 기준 정산 (순마진 계산 시 시트의 배송비 차감)",
            value=True,
            key="ledger_free_ship",
        )

        ledger_rows = []
        total_rev, total_wholesale_cost, total_ship_cost, total_naver_fee, total_ad_cost, total_qty_sold = 0, 0, 0, 0, 0, 0

        for idx, row in df.iterrows():
            p_name = str(row.get("상품명", f"상품 {idx+1}"))
            w_name = str(row.get("도매처명", "-"))
            w_p = int(row.get("도매원가_num", 0))
            s_p = int(row.get("판매가_num", 0))
            raw_ship_p = int(row.get("배송비_num", 0))
            qty = int(row.get("누적판매수량_num", 0))
            ad_c = int(row.get("광고및기타지출_num", 0))
            min_p = extract_min_price_warning(str(row.get("메모_str", "")))

            unit_ship = raw_ship_p if ledger_free_ship else 0
            unit_fee = int(round(s_p * (ledger_fee_rate / 100)))
            unit_margin = s_p - w_p - unit_ship - unit_fee

            item_rev = s_p * qty
            item_w_cost = w_p * qty
            item_ship_cost = unit_ship * qty
            item_fee_cost = unit_fee * qty
            item_total_exp = item_w_cost + item_ship_cost + item_fee_cost + ad_c
            item_net_profit = item_rev - item_total_exp
            item_roi = (item_net_profit / item_rev * 100) if item_rev > 0 else 0.0

            total_rev += item_rev
            total_wholesale_cost += item_w_cost
            total_ship_cost += item_ship_cost
            total_naver_fee += item_fee_cost
            total_ad_cost += ad_c
            total_qty_sold += qty

            ledger_rows.append({
                "상품인덱스": idx,
                "상품명": p_name,
                "도매처": w_name,
                "판매단가": f"{s_p:,}원",
                "개당순마진": f"{unit_margin:,}원",
                "준수가": f"{min_p:,}원" if min_p > 0 else "-",
                "판매수량": f"{qty:,}개",
                "총매출액 (수익)": f"{item_rev:,}원",
                "도매원가 합계": f"{item_w_cost:,}원",
                "배송비 합계": f"{item_ship_cost:,}원",
                "수수료 합계": f"{item_fee_cost:,}원",
                "광고/기타지출": f"{ad_c:,}원",
                "최종 순수익": item_net_profit,
                "순수익(표시)": f"{item_net_profit:,}원",
                "실마진율": f"{item_roi:.1f}%",
            })

        total_ad_and_extra = total_ad_cost + extra_fixed_cost
        total_expense = total_wholesale_cost + total_ship_cost + total_naver_fee + total_ad_and_extra
        final_net_profit = total_rev - total_expense
        overall_margin_rate = (final_net_profit / total_rev * 100) if total_rev > 0 else 0.0
        df_ledger = pd.DataFrame(ledger_rows)

        with sub_f1:
            k1, k2, k3, k4 = st.columns(4)
            k1.metric("📈 총 매출액 (Gross 수익)", f"{total_rev:,}원")
            k2.metric(
                "💸 총 지출 합계 (원가+배송+수수료+광고)",
                f"{total_expense:,}원",
                f"-원가 {total_wholesale_cost:,} / 배송 {total_ship_cost:,}원",
                delta_color="inverse",
            )
            k3.metric("💎 최종 순수익 (Net Profit)", f"{final_net_profit:,}원", f"마진율 {overall_margin_rate:.1f}%")
            k4.metric("📢 마케팅·기타 총지출", f"{total_ad_and_extra:,}원", f"네이버수수료 {total_naver_fee:,}원 별도", delta_color="off")

            st.caption(f"※ 기준 수수료율 {ledger_fee_rate:.2f}% 가정 (실제 수수료는 매출 등급·유입 경로에 따라 달라질 수 있습니다).")
            if G_HAS_PROD and not df_ledger.empty:
                sel_l_rows = df_ledger[df_ledger["상품인덱스"] == G_IDX]
                if not sel_l_rows.empty:
                    sr_l = sel_l_rows.iloc[0]
                    st.info(
                        f"📌 선택 상품 **`{sr_l['상품명']}`** 현황 — "
                        f"개당 순마진 **{sr_l['개당순마진']}** · 판매수량 **{sr_l['판매수량']}** · "
                        f"누적 순수익 **{sr_l['순수익(표시)']}** (실마진율 {sr_l['실마진율']})"
                    )

            st.markdown("---")
            col_l_table, col_l_chart = st.columns([1.35, 1.15], gap="large")
            with col_l_table:
                st.markdown(f"#### 📋 [{settlement_ym}] 상품별 수익·지출 상세 명세서")
                display_cols = [
                    "상품명", "도매처", "판매단가", "개당순마진", "준수가",
                    "판매수량", "총매출액 (수익)", "도매원가 합계", "배송비 합계",
                    "수수료 합계", "광고/기타지출", "순수익(표시)", "실마진율",
                ]
                st.dataframe(df_ledger[display_cols], use_container_width=True, hide_index=True)

                csv_backup_bytes = df_ledger[display_cols].to_csv(index=False).encode("utf-8-sig")
                st.download_button(
                    label=f"💾 [{settlement_ym}] 상품별 정산 상세내역 CSV 다운로드",
                    data=csv_backup_bytes,
                    file_name=f"스마트스토어_정산장부_{settlement_ym}.csv",
                    mime="text/csv",
                    use_container_width=True,
                )

            with col_l_chart:
                st.markdown("#### 🏆 효자 상품 순수익 랭킹 (가로형 한눈에 보기)")
                df_ranked = df_ledger.sort_values(by="최종 순수익", ascending=False).reset_index(drop=True)
                max_profit = max(df_ranked["최종 순수익"].max(), 1) if not df_ranked.empty else 1

                rank_bars_html = ""
                medals = ["🥇 1위", "🥈 2위", "🥉 3위"]
                for r_idx, r_row in df_ranked.iterrows():
                    rank_label = medals[r_idx] if r_idx < 3 else f"🏅 {r_idx + 1}위"
                    p_val = int(r_row["최종 순수익"])
                    bar_pct = max(0, min(100, int((p_val / max_profit) * 100))) if p_val > 0 else 0
                    bar_color = "#10b981" if r_idx == 0 else ("#3b82f6" if r_idx == 1 else ("#6366f1" if r_idx == 2 else "#64748b"))
                    val_color = "#34d399" if p_val >= 0 else "#f87171"
                    sel_star = "⭐ " if (G_HAS_PROD and int(r_row["상품인덱스"]) == G_IDX) else ""
                    esc_rname = html_lib.escape(str(r_row["상품명"]))

                    rank_bars_html += f"""
                    <div class="rank-card">
                        <div class="rank-header">
                            <div class="rank-title"><span class="rank-badge" style="background:{bar_color};">{rank_label}</span><span>{sel_star}{esc_rname}</span></div>
                            <div class="rank-profit" style="color:{val_color};">{p_val:,}원 <span class="sub-info">({r_row['판매수량']} / 마진 {r_row['실마진율']})</span></div>
                        </div>
                        <div class="progress-bg"><div class="progress-fill" style="width:{bar_pct}%; background:{bar_color};"></div></div>
                    </div>
                    """

                ranking_component_html = f"""
                <!DOCTYPE html><html><head><meta charset="utf-8">
                <style>
                    body {{ margin:0; padding:0; font-family:'Malgun Gothic',sans-serif; background:transparent; }}
                    .rank-container {{ background:#1e293b; border:1px solid #334155; border-radius:12px; padding:16px; color:#f8fafc; }}
                    .rank-card {{ margin-bottom:14px; }}
                    .rank-card:last-child {{ margin-bottom:0; }}
                    .rank-header {{ display:flex; justify-content:space-between; align-items:center; margin-bottom:6px; gap:8px; flex-wrap:wrap; }}
                    .rank-title {{ display:flex; align-items:center; gap:8px; font-size:14px; font-weight:800; color:#fff; }}
                    .rank-badge {{ font-size:11.5px; padding:2px 8px; border-radius:6px; color:#fff; font-weight:900; }}
                    .rank-profit {{ font-size:14.5px; font-weight:900; }}
                    .sub-info {{ font-size:11.5px; color:#94a3b8; font-weight:normal; }}
                    .progress-bg {{ width:100%; height:12px; background:#0f172a; border-radius:999px; overflow:hidden; }}
                    .progress-fill {{ height:100%; border-radius:999px; }}
                </style></head>
                <body><div class="rank-container">{rank_bars_html}</div></body></html>
                """
                components.html(ranking_component_html, height=max(240, len(df_ranked) * 64 + 35), scrolling=True)

        with sub_f2:
            st.subheader("🗓️ 월별 정산 기록 마감 & 🧾 세금계산서(지출증빙) 누락 방지 체크리스트")
            tsv_monthly_row = f"{settlement_ym}\t{total_rev}\t{total_wholesale_cost}\t{total_naver_fee}\t{total_ad_and_extra}\t{final_net_profit}\t{overall_margin_rate:.1f}%"
            pretty_monthly_preview = (
                f"📌 [구글 시트 '월별_수익지출_요약' 탭 A열 클릭 후 Ctrl+V 하면 7칸에 자동 입력됩니다]\n"
                f"• 기준월: {settlement_ym} | • 총매출액: {total_rev:,}원 | • 도매원가합계: {total_wholesale_cost:,}원 | "
                f"• 네이버수수료: {total_naver_fee:,}원 | • 광고및기타지출: {total_ad_and_extra:,}원 | • 최종순수익: {final_net_profit:,}원 ({overall_margin_rate:.1f}%)\n"
                f"※ 참고: 무료배송 기준 정산으로 별도 차감된 배송비 합계는 {total_ship_cost:,}원입니다."
            )
            render_copy_box(
                f"📥 [{settlement_ym}] 월간 정산 마감 데이터 한 줄 복사",
                tsv_monthly_row,
                "monthly_tsv",
                "#2563eb",
                160,
                display_text=pretty_monthly_preview,
            )

            if not df_monthly_raw.empty and "기준월" in df_monthly_raw.columns:
                df_m_valid = df_monthly_raw[df_monthly_raw["기준월"].astype(str).str.match(r"^20\d{2}-\d{2}")].copy()
            else:
                df_m_valid = pd.DataFrame()

            if not df_m_valid.empty:
                for m_col in ["총매출액", "도매원가합계", "네이버수수료합계", "광고및기타지출", "최종순수익"]:
                    df_m_valid[f"{m_col}_num"] = pd.to_numeric(
                        df_m_valid.get(m_col, pd.Series([0] * len(df_m_valid))).astype(str).str.replace(r"[^0-9.-]", "", regex=True),
                        errors="coerce",
                    ).fillna(0)

                m_hist_left, m_hist_right = st.columns([1.3, 1.2], gap="large")
                with m_hist_left:
                    st.markdown("#### 📜 구글 시트에 저장된 월별 수익·지출 누적 장부")
                    m_show_rows = [{
                        "기준월": str(m_r["기준월"]),
                        "총매출액": f"{int(m_r['총매출액_num']):,}원",
                        "도매원가합계": f"{int(m_r['도매원가합계_num']):,}원",
                        "수수료합계": f"{int(m_r['네이버수수료합계_num']):,}원",
                        "광고/기타지출": f"{int(m_r['광고및기타지출_num']):,}원",
                        "최종순수익": f"{int(m_r['최종순수익_num']):,}원",
                        "수익률": f"{(m_r['최종순수익_num'] / m_r['총매출액_num'] * 100) if m_r['총매출액_num'] > 0 else 0.0:.1f}%",
                    } for _, m_r in df_m_valid.iterrows()]
                    st.dataframe(pd.DataFrame(m_show_rows), use_container_width=True, hide_index=True)

                with m_hist_right:
                    st.markdown("#### 📈 월별 매출 & 최종 순수익 성장 추이")
                    max_m_rev = max(df_m_valid["총매출액_num"].max(), 1)
                    m_bars_html = ""
                    for _, m_r in df_m_valid.iterrows():
                        rev_v, net_v = int(m_r["총매출액_num"]), int(m_r["최종순수익_num"])
                        rev_w = max(2, min(100, int((rev_v / max_m_rev) * 100)))
                        net_w = max(2, min(100, int((net_v / max_m_rev) * 100))) if net_v > 0 else 0
                        esc_ym = html_lib.escape(str(m_r["기준월"]))
                        m_bars_html += f"""
                        <div style="margin-bottom:12px;">
                            <div style="display:flex;justify-content:space-between;font-size:13.5px;font-weight:800;color:#fff;margin-bottom:4px;">
                                <span>🗓️ {esc_ym}</span><span>매출 {rev_v:,}원 / <span style="color:#34d399;">순수익 {net_v:,}원</span></span>
                            </div>
                            <div style="width:100%;height:10px;background:#0f172a;border-radius:999px;overflow:hidden;margin-bottom:3px;"><div style="width:{rev_w}%;height:100%;background:#3b82f6;"></div></div>
                            <div style="width:100%;height:10px;background:#0f172a;border-radius:999px;overflow:hidden;"><div style="width:{net_w}%;height:100%;background:#10b981;"></div></div>
                        </div>
                        """
                    components.html(
                        f"<!DOCTYPE html><html><body style='margin:0;font-family:Malgun Gothic,sans-serif;'><div style='background:#1e293b;border:1px solid #334155;border-radius:12px;padding:16px;'><div style='font-size:12px;color:#94a3b8;margin-bottom:10px;'>🟦 파란 바: 월 총매출액 | 🟩 초록 바: 월 최종 순수익</div>{m_bars_html}</div></body></html>",
                        height=max(180, len(df_m_valid) * 62 + 50),
                        scrolling=True,
                    )

            st.markdown("---")
            st.markdown("#### 🧾 [매월 초 10일 전 권장] 도매처 매입 세금계산서 & 지출증빙 체크리스트")
            st.caption("도매처 예치금(이머니) 등으로 발주한 내역은 보통 익월 10일 전까지 전자세금계산서(또는 지출증빙 현금영수증) 발행 여부를 확인해 두어야 부가세·종합소득세 신고 시 비용 누락을 줄일 수 있습니다.")
            tx_chk1 = st.checkbox("1️⃣ [도매매/도매꾹/도매의신] 마이페이지 ➔ 세금계산서/현금영수증 메뉴에서 전월 구매확정 건 전자세금계산서 발행 완료 확인", key="tx_chk1")
            tx_chk2 = st.checkbox("2️⃣ [오너클랜/기타 도매처] 정산관리 ➔ 전월 발주분 매입 세금계산서 국세청(홈택스) 전송 여부 확인", key="tx_chk2")
            tx_chk3 = st.checkbox("3️⃣ [스마트스토어 센터] 정산관리 ➔ 세금계산서 조회에서 '네이버페이 수수료 매입 세금계산서' 금액 대조 완료", key="tx_chk3")
            tx_chk4 = st.checkbox("4️⃣ [국세청 홈택스] 위탁 발주에 사용하는 사업자 신용/체크카드가 홈택스 '사업용신용카드'에 등록되어 있는지 확인", key="tx_chk4")
            if all([tx_chk1, tx_chk2, tx_chk3, tx_chk4]):
                st.success("🛡️ 이번 달 주요 매입 지출증빙 점검 항목을 모두 확인하셨습니다.")

        with sub_f_tier:
            st.subheader("👑 스마트스토어 등급 상승 (씨앗 ➡️ 새싹 ➡️ 파워 ➡️ 빅파워) 달성 시뮬레이터")
            st.caption("※ 등급 기준은 네이버 정책 변경에 따라 달라질 수 있으므로 스마트스토어 센터 공지도 함께 확인하세요.")
            tr1, tr2, tr3 = st.columns(3)
            with tr1:
                curr_3m_cnt = st.number_input("최근 3개월 누적 판매 건수 (기본: 시트 누적 합계 · 수정 가능)", value=max(0, int(total_qty_sold)), step=10, min_value=0, key="tier_cnt")
            with tr2:
                curr_3m_rev = st.number_input("최근 3개월 누적 매출액 (기본: 시트 누적 합계 · 수정 가능)", value=max(0, int(total_rev)), step=500000, min_value=0, key="tier_rev")
            with tr3:
                remain_days = st.slider("이번 달 등급 심사 마감까지 남은 일수 (일)", min_value=1, max_value=90, value=20, key="tier_days")

            tiers = [
                ("🌱 새싹 등급", 100, 2000000),
                ("⚡ 파워 등급 (1차 핵심 목표)", 300, 8000000),
                ("🔥 빅파워 등급", 1500, 40000000),
                ("💎 프리미엄 등급", 4000, 80000000),
            ]

            for t_name, req_cnt, req_rev in tiers:
                cnt_pct = min(100.0, (curr_3m_cnt / req_cnt) * 100) if req_cnt > 0 else 0.0
                rev_pct = min(100.0, (curr_3m_rev / req_rev) * 100) if req_rev > 0 else 0.0
                need_cnt = max(0, req_cnt - curr_3m_cnt)
                need_rev = max(0, req_rev - curr_3m_rev)
                daily_need_cnt = (need_cnt / remain_days) if remain_days > 0 else need_cnt
                daily_need_rev = int(need_rev / remain_days) if remain_days > 0 else need_rev

                with st.container(border=True):
                    st.markdown(f"#### {t_name} (참고 기준: 3개월 {req_cnt:,}건 이상 & 매출 {req_rev:,}원 이상)")
                    tc1, tc2 = st.columns(2)
                    with tc1:
                        st.progress(min(1.0, max(0.0, cnt_pct / 100.0)), text=f"📦 판매건수 달성률: {cnt_pct:.1f}% ({curr_3m_cnt:,} / {req_cnt:,}건)")
                    with tc2:
                        st.progress(min(1.0, max(0.0, rev_pct / 100.0)), text=f"💰 매출액 달성률: {rev_pct:.1f}% ({curr_3m_rev:,} / {req_rev:,}원)")

                    if need_cnt == 0 and need_rev == 0:
                        st.success(f"🎉 **{t_name}** 참고 기준(건수·매출)을 모두 충족하셨습니다. (판매자 평점·취소율 등 추가 조건 확인 필요)")
                    else:
                        st.info(f"🎯 **남은 목표:** 건수 **{need_cnt:,}건** / 매출 **{need_rev:,}원** 추가 필요 👉 앞으로 {remain_days}일간 **하루 평균 {daily_need_cnt:.1f}건 ({daily_need_rev:,}원/일)** 판매 시 도달")

        with sub_f_bundle:
            st.subheader("🎁 나만의 묶음세트 기획 & 자동 생성 스튜디오 (최저가 비교 탈출용)")
            st.caption(f"🔄 사이드바 선택 상품 자동 연동: **`{G_NAME}`** · 분류: `{G_CAT}` · 구성: `{G_BUNDLE_LBL}`")
            st.write(
                "도매처 단품 그대로 올리면 단순 가격 비교에 밀리기 쉽습니다. **같은 도매처의 소모품·쇼핑백·전용 파우치를 합배송으로 묶어 "
                "'풀패키지'로 구성**하면 차별화와 마진 여력을 키우는 데 유리합니다."
            )

            if G_MIN_P > 0:
                st.warning(f"⚠️ 이 상품의 시트 메모 기준 판매준수가는 **{G_MIN_P:,}원**입니다. 할인·쿠폰 적용 후 최종 실결제가가 준수가 미만으로 내려가지 않도록 확인하세요.")
            if G_FACTS.get("bundle_unverified"):
                st.warning("⚠️ 메모에 `합배송 미확인` 표시가 있습니다. 도매처 장바구니에서 실제 배송비가 1회만 부과되는지 먼저 확인하세요.")
            if G_BUNDLE == "double":
                st.info("📦 이미 **동일 제품 2세트**로 분류된 상품입니다. 무료증정 행사가 아니라면 옵션·상품명에 `1+1` 대신 **`2세트 구성`**으로 표기하는 편이 일반적으로 안전합니다.")

            def_gift_name, def_gift_w, def_pkg_add = suggest_gift_by_category(G_CAT)

            bs_c1, bs_c2, bs_c3 = st.columns(3)
            with bs_c1:
                bs_main_name = st.text_input("본품 상품명", value=G_NAME, key=_gk("bs_m_name"))
                bs_main_w = st.number_input("본품 도매원가 (원)", value=max(0, int(G_W_PRICE)), step=500, min_value=0, key=_gk("bs_m_w"))
                bs_main_s = st.number_input("옵션① 실속 단품 판매가 (원)", value=max(0, int(G_S_PRICE)), step=500, min_value=0, key=_gk("bs_m_s"))
            with bs_c2:
                bs_gift_name = st.text_input("함께 묶을 사은품/부자재명 (카테고리 자동 추천)", value=def_gift_name, key=_gk("bs_g_name"))
                bs_gift_w = st.number_input("사은품 도매원가 (원, 동일 도매처 합배송 가정)", value=def_gift_w, step=200, min_value=0, key=_gk("bs_g_w"))
                bs_pkg_add = st.number_input("옵션② 풀패키지 추가금 (원)", value=def_pkg_add, step=100, min_value=0, key=_gk("bs_pkg_add"))
            with bs_c3:
                bs_ship = st.number_input("도매처 1회 출고 택배비 (원)", value=max(0, int(G_SHIP)), step=500, min_value=0, key=_gk("bs_ship"))
                bs_double_disc = st.number_input("옵션③ 2세트 구성 할인액 (원)", value=3000, step=500, min_value=0, key=_gk("bs_d_disc"))
                bs_free_ship = st.checkbox("옵션②·③ 무료배송 혜택 적용", value=True, key=_gk("bs_free_ship"))

            st.caption(f"※ 동일 공급사 합배송 1회 부과 가정 · 수수료 {ledger_fee_rate:.2f}% 기준 (캔·유리병 등 무거운 묶음은 도매처 장바구니에서 실제 배송비 확인 필요)")

            fee_r_bs = ledger_fee_rate / 100.0
            opt1_price = bs_main_s
            opt1_fee = int(round((opt1_price + bs_ship) * fee_r_bs))
            opt1_net = opt1_price - bs_main_w - opt1_fee

            opt2_price = bs_main_s + bs_pkg_add
            opt2_ship_burden = bs_ship if bs_free_ship else 0
            opt2_fee_base = opt2_price if bs_free_ship else (opt2_price + bs_ship)
            opt2_fee = int(round(opt2_fee_base * fee_r_bs))
            opt2_net = opt2_price - (bs_main_w + bs_gift_w) - opt2_ship_burden - opt2_fee

            opt3_price = (opt2_price * 2) - bs_double_disc
            opt3_ship_burden = bs_ship if bs_free_ship else 0
            opt3_fee_base = opt3_price if bs_free_ship else (opt3_price + bs_ship)
            opt3_fee = int(round(opt3_fee_base * fee_r_bs))
            opt3_net = opt3_price - ((bs_main_w + bs_gift_w) * 2) - opt3_ship_burden - opt3_fee

            bm1, bm2, bm3 = st.columns(3)
            bm1.info(
                f"📦 **옵션① 실속 단품**\n\n"
                f"- 판매가: **{opt1_price:,}원** (+배송비 {bs_ship:,}원)\n"
                f"- 구성: 본품 1개\n"
                f"- **개당 예상 순수익: `{opt1_net:,}원`**"
            )
            bm2.success(
                f"🔥 **옵션② [MD추천] 풀패키지**\n\n"
                f"- 판매가: **{opt2_price:,}원** ({'무료배송' if bs_free_ship else f'유료배송 +{bs_ship:,}원'})\n"
                f"- 구성: 본품 1 + {bs_gift_name}\n"
                f"- **건당 예상 순수익: `{opt2_net:,}원`** (단품 대비 **{opt2_net - opt1_net:+,}원**)"
            )
            bm3.warning(
                f"👑 **옵션③ 2세트 구성 패키지**\n\n"
                f"- 판매가: **{opt3_price:,}원** ({'무료배송' if bs_free_ship else f'유료배송 +{bs_ship:,}원'})\n"
                f"- 구성: 본품 2 + {bs_gift_name} 2세트\n"
                f"- **건당 예상 순수익: `{opt3_net:,}원`** (단품 대비 **{opt3_net - opt1_net:+,}원**)"
            )

            # 판매준수가 하회 여부 체크 (이미 2세트/조합 상품이면 이중 곱셈 방지)
            if G_MIN_P > 0:
                is_already_bundle = G_BUNDLE in ("double", "combo")
                violated = []
                if opt1_price < G_MIN_P:
                    violated.append(f"단품({opt1_price:,}원, 준수가 {G_MIN_P:,}원 미만)")
                if opt2_price < G_MIN_P:
                    violated.append(f"풀패키지({opt2_price:,}원, 준수가 {G_MIN_P:,}원 미만)")
                if (not is_already_bundle) and (opt3_price < G_MIN_P * 2):
                    violated.append(f"2세트({opt3_price:,}원, 준수가×2={G_MIN_P * 2:,}원 미만)")
                if violated:
                    st.error("🚨 **[판매준수가 위반 주의!]** " + ", ".join(violated) + " — 공급 중단 예방을 위해 가격·쿠폰을 조정하세요.")
                elif is_already_bundle:
                    st.caption(f"ℹ️ 이미 세트/조합 상품이므로 옵션③({opt3_price:,}원)은 공급사 기준 **2배 구성 준수가**를 별도로 확인하세요.")

            # 스마트스토어 +50% 옵션가 규정 참고 체크
            max_legal_add = int(opt1_price * 0.5) if opt1_price >= 10000 else opt1_price
            opt3_add_amt = opt3_price - opt1_price
            if opt3_add_amt > max_legal_add:
                st.error(
                    f"🚨 **[네이버 옵션가 한도 초과 주의!]** 대표가({opt1_price:,}원) 기준 허용 옵션 추가금은 통상 `+{max_legal_add:,}원`까지입니다.\n"
                    f"- 옵션③ 추가금(`+{opt3_add_amt:,}원`)이 한도를 넘으므로, **① '옵션② 풀패키지({opt2_price:,}원)'를 대표 판매가로 설정**하거나 "
                    f"**② 2세트 구성은 별도 상품(또는 추가상품)으로 등록**하세요."
                )
            else:
                st.success(f"🛡️ **[네이버 옵션 추가금 참고 기준 통과]** 옵션 추가금이 통상 한도(`+{max_legal_add:,}원`) 이내입니다.")

            bs_left, bs_right = st.columns([1.0, 1.25], gap="large")
            with bs_left:
                option_copy_text = (
                    f"[스마트스토어 옵션 입력 복사용 세트]\n"
                    f"• 옵션명: 구성 선택\n"
                    f"1) 01. 실속 단품 ({bs_main_name}) | 추가금: 0원 | 판매가: {opt1_price:,}원\n"
                    f"2) 02. [추천] 풀패키지 ({bs_main_name} + {bs_gift_name}) | 추가금: +{bs_pkg_add:,}원 | 판매가: {opt2_price:,}원\n"
                    f"3) 03. [세트할인] 2세트 구성 (본품2 + {bs_gift_name} 2세트) | 추가금: +{opt3_add_amt:,}원 | 판매가: {opt3_price:,}원\n\n"
                    f"[추천 묶음 상품명]\n"
                    f"{bs_main_name} + {bs_gift_name} 풀세트 구성 패키지"
                )
                render_copy_box("📋 스마트스토어 옵션 입력값 & 묶음 상품명 1초 복사", option_copy_text, "bs_opt_copy", "#1e3a8a", 270)

            with bs_right:
                ship_txt_badge = "무료배송" if bs_free_ship else "유료배송"
                safe_bs_main = html_lib.escape(bs_main_name)
                safe_bs_gift = html_lib.escape(bs_gift_name)
                bs_safe_fname = re.sub(r"[^가-힣a-zA-Z0-9_-]", "_", G_SHORT_NAME)[:20] or "bundle"
                bs_card_html = f"""
                <!DOCTYPE html><html><head><meta charset="utf-8">
                <script src="https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"></script>
                </head><body style="margin:0;font-family:'Malgun Gothic',sans-serif;">
                    <button onclick="dlBundleCard()" style="width:100%;background:#111827;color:#fff;border:none;padding:14px;border-radius:8px;font-size:15px;font-weight:900;cursor:pointer;margin-bottom:10px;">
                        📸 상세페이지 삽입용 '묶음세트 구성 한눈에 보기(PNG)' 다운로드
                    </button>
                    <div id="bundleCardBox" style="background:#ffffff;border:3px solid #1e293b;border-radius:14px;overflow:hidden;max-width:650px;margin:0 auto;">
                        <div style="background:#1e293b;color:#ffffff;padding:16px 20px;text-align:center;">
                            <div style="font-size:12px;color:#facc15;font-weight:900;letter-spacing:1px;">PACKAGE COMPARISON GUIDE</div>
                            <div style="font-size:20px;font-weight:900;margin-top:4px;">🎁 [{safe_bs_main}] 나에게 딱 맞는 구성 고르기</div>
                        </div>
                        <div style="padding:18px;background:#f8fafc;">
                            <table width="100%" style="border-collapse:collapse;text-align:center;font-size:13px;background:#ffffff;">
                                <tr bgcolor="#334155" style="color:#ffffff;font-weight:900;">
                                    <td style="padding:10px;border:1px solid #cbd5e1;width:30%;">옵션① 실속 단품</td>
                                    <td style="padding:10px;border:1px solid #cbd5e1;width:36%;background:#03c75a;">🔥 옵션② 추천 풀패키지</td>
                                    <td style="padding:10px;border:1px solid #cbd5e1;width:34%;background:#e11d48;">👑 옵션③ 2세트 구성</td>
                                </tr>
                                <tr>
                                    <td style="padding:12px 8px;border:1px solid #cbd5e1;color:#334155;">본품 1개 단독 구성</td>
                                    <td style="padding:12px 8px;border:1px solid #cbd5e1;background:#ecfdf5;font-weight:900;color:#065f46;">본품 1개 +<br>{safe_bs_gift}</td>
                                    <td style="padding:12px 8px;border:1px solid #cbd5e1;background:#fff1f2;font-weight:900;color:#9f1239;">본품 2개 +<br>{safe_bs_gift} 2세트</td>
                                </tr>
                                <tr>
                                    <td style="padding:12px 8px;border:1px solid #cbd5e1;font-size:16px;font-weight:900;color:#111;">{opt1_price:,}원<div style="font-size:11px;color:#64748b;font-weight:normal;">배송비 별도</div></td>
                                    <td style="padding:12px 8px;border:1px solid #cbd5e1;background:#ecfdf5;font-size:18px;font-weight:900;color:#03c75a;">{opt2_price:,}원<div style="font-size:11px;color:#065f46;">🚚 {ship_txt_badge}</div></td>
                                    <td style="padding:12px 8px;border:1px solid #cbd5e1;background:#fff1f2;font-size:18px;font-weight:900;color:#e11d48;">{opt3_price:,}원<div style="font-size:11px;color:#9f1239;">🎉 {bs_double_disc:,}원 세트할인</div></td>
                                </tr>
                            </table>
                        </div>
                        <div style="background:#ffffff;padding:10px 16px;text-align:center;font-size:12.5px;font-weight:800;color:#1e3a8a;border-top:1px solid #e2e8f0;">
                            💡 사은품까지 한 번에 챙기시려면 [옵션② 풀패키지] 구성을 추천드립니다!
                        </div>
                    </div>
                    <script>
                    function dlBundleCard() {{
                        html2canvas(document.getElementById('bundleCardBox'), {{ scale:2, backgroundColor:'#ffffff' }}).then(c => {{
                            const a = document.createElement('a'); a.download='묶음세트비교_{bs_safe_fname}.png'; a.href=c.toDataURL('image/png'); a.click();
                        }});
                    }}
                    </script>
                </body></html>
                """
                components.html(bs_card_html, height=340, scrolling=False)

        with sub_f3:
            st.subheader("🚨 도매처 '개별배송(수량별 택배비 반복부과)' 함정 경보기 · ➕ 추가상품 업셀링 시뮬레이터")
            st.caption(f"🔄 사이드바 선택 상품 자동 연동: **`{G_NAME}`** · 분류: `{G_CAT}`")
            if G_FACTS.get("bundle_unverified"):
                st.warning("⚠️ 메모에 `합배송 미확인` 표시가 있습니다. 도매처 장바구니에 2~3개를 담아 택배비가 실제로 1회만 붙는지 반드시 확인하세요.")

            bd1, bd2, bd3, bd4 = st.columns(4)
            with bd1:
                b_unit_w = st.number_input("1개당 도매원가 (원)", value=max(0, int(G_W_PRICE)), step=500, min_value=0, key=_gk("f3_w"))
            with bd2:
                b_unit_s = st.number_input("1개 단품 판매가 (원)", value=max(0, int(G_S_PRICE)), step=500, min_value=0, key=_gk("f3_s"))
            with bd3:
                b_ship_cost = st.number_input("도매처 기본 택배비 (원)", value=max(0, int(G_SHIP)), step=500, min_value=0, key=_gk("f3_ship"))
            with bd4:
                b_bundle_disc = st.number_input("2개 구매 시 고객 추가할인액 (원)", value=2000, step=500, min_value=0, key=_gk("f3_disc"))

            w_ship_rule = st.radio(
                "🚨 [필수 확인] 도매처 상세페이지의 '묶음배송 / 택배비 부과 조건'을 선택하세요",
                [
                    "🟢 합배송 가능 (고객이 2~3개를 사도 도매처 택배비는 1번만 부과됨)",
                    "🔴 묶음배송 불가 / 수량별 반복 부과 (부피·무게 큰 상품 등 1개마다 택배비가 각각 부과됨)",
                ],
                index=1 if G_FACTS.get("bundle_unverified") else 0,
                horizontal=True,
                key=_gk("f3_rule"),
            )

            fee_r = ledger_fee_rate / 100.0
            single_fee = int(round((b_unit_s + b_ship_cost) * fee_r))
            single_net = (b_unit_s + b_ship_cost) - b_unit_w - b_ship_cost - single_fee

            actual_w_ship_2 = b_ship_cost if "🟢" in w_ship_rule else (b_ship_cost * 2)
            actual_w_ship_3 = b_ship_cost if "🟢" in w_ship_rule else (b_ship_cost * 3)

            bundle2_pay = (b_unit_s * 2) - b_bundle_disc
            bundle2_fee = int(round(bundle2_pay * fee_r))
            bundle2_net = bundle2_pay - (b_unit_w * 2) - actual_w_ship_2 - bundle2_fee

            bundle3_pay = (b_unit_s * 3) - (b_bundle_disc * 2)
            bundle3_fee = int(round(bundle3_pay * fee_r))
            bundle3_net = bundle3_pay - (b_unit_w * 3) - actual_w_ship_3 - bundle3_fee

            if "🔴" in w_ship_rule:
                st.error(
                    f"🚨 **[개별배송 함정 경보]** 이 상품은 도매처에서 수량마다 택배비를 중복 부과(2개 주문 시 {actual_w_ship_2:,}원, 3개 주문 시 {actual_w_ship_3:,}원)하는 조건으로 가정됩니다. "
                    f"스마트스토어 등록 시 배송비 템플릿을 **'수량별 반복부과(1개당 {b_ship_cost:,}원)'**로 설정하고 **'묶음배송 불가'**로 체크해 역마진을 방지하세요."
                )
            if G_MIN_P > 0 and G_BUNDLE == "single":
                v_msgs = []
                if bundle2_pay < G_MIN_P * 2:
                    v_msgs.append(f"2개 세트({bundle2_pay:,}원 < 준수가×2 {G_MIN_P * 2:,}원)")
                if bundle3_pay < G_MIN_P * 3:
                    v_msgs.append(f"3개 세트({bundle3_pay:,}원 < 준수가×3 {G_MIN_P * 3:,}원)")
                if v_msgs:
                    st.error("🚨 **[판매준수가 하회 주의]** " + ", ".join(v_msgs) + " — 다수 구매 할인액을 줄이세요.")

            bc1, bc2, bc3 = st.columns(3)
            bc1.info(f"📦 **단품 1개 판매 시 (유료배송)**\n\n- 고객 결제액: {b_unit_s:,}원 (+배송비 {b_ship_cost:,}원)\n- **예상 순수익: {single_net:,}원**")
            bc2.success(f"🔥 **2개 세트 ({b_bundle_disc:,}원 할인 + 무료배송 시)**\n\n- 도매처 지출 택배비: {actual_w_ship_2:,}원\n- **예상 순수익: {bundle2_net:,}원** (단품 대비 **{bundle2_net - single_net:+,}원**)")
            bc3.warning(f"👑 **3개 세트 ({b_bundle_disc * 2:,}원 할인 + 무료배송 시)**\n\n- 도매처 지출 택배비: {actual_w_ship_3:,}원\n- **예상 순수익: {bundle3_net:,}원** (단품 대비 **{bundle3_net - single_net:+,}원**)")

            st.markdown("---")
            def_addon_name, def_addon_w, def_addon_s = suggest_gift_by_category(G_CAT)
            st.markdown(f"#### ➕ 2. 스마트스토어 '추가상품(추천 예시: {def_addon_name})' 업셀링 마진 시뮬레이터")
            up1, up2, up3, up4 = st.columns(4)
            with up1:
                addon_w_cost = st.number_input("추가상품 도매원가 (원)", value=def_addon_w, step=200, min_value=0, key=_gk("f3_addon_w"))
            with up2:
                addon_s_price = st.number_input("추가상품 스토어 판매가 (원)", value=def_addon_s, step=200, min_value=0, key=_gk("f3_addon_s"))
            with up3:
                addon_pick_rate = st.slider("구매 고객 중 추가상품 동시 선택 비율 (%)", 5, 100, 35, key=_gk("f3_addon_rate"))
            with up4:
                def_base_ord = max(1, int(G_QTY)) if (G_HAS_PROD and G_QTY > 0) else 50
                monthly_base_orders = st.number_input("본품 월평균 주문 건수 (건)", value=def_base_ord, step=10, min_value=1, key=_gk("f3_base_ord"))

            addon_unit_fee = int(round(addon_s_price * fee_r))
            addon_unit_net = addon_s_price - addon_w_cost - addon_unit_fee
            expected_addon_sales = int(round(monthly_base_orders * (addon_pick_rate / 100.0)))
            monthly_extra_profit = addon_unit_net * expected_addon_sales

            uc1, uc2, uc3 = st.columns(3)
            uc1.metric(
                "💎 추가상품 1개당 예상 순수익 (합배송 가정)",
                f"+{addon_unit_net:,}원",
                f"마진율 {(addon_unit_net / addon_s_price * 100) if addon_s_price > 0 else 0:.1f}%",
            )
            uc2.metric(f"📦 월 예상 추가상품 판매량 ({addon_pick_rate}% 선택)", f"{expected_addon_sales}개 / 월")
            uc3.metric("🚀 월 추가 예상 순수익", f"+{monthly_extra_profit:,}원 / 월", f"연간 환산 +{monthly_extra_profit * 12:,}원")

        with sub_f4:
            st.markdown("#### 📉 1. [블로그·카페 직접 유입 vs 네이버 쇼핑 검색] 수수료 절감액 추정 계산기")
            st.caption("※ 기본 주문관리 수수료·쇼핑 연동 수수료율은 매출 등급 및 네이버 수수료 정책에 따라 달라질 수 있으므로 실제 정산률에 맞춰 조정하세요.")
            fc1, fc2, fc3 = st.columns(3)
            with fc1:
                ch_monthly_rev = st.number_input("기준 월 총 매출액 (원)", value=max(0, int(total_rev)), step=500000, min_value=0, key="fc_rev")
            with fc2:
                blog_direct_share = st.slider("내 블로그·카페 직접 링크 유입 결제 비중 (%)", 0, 100, 65, key="fc_share")
            with fc3:
                base_pay_fee_pct = st.number_input("기본 네이버페이 주문관리 수수료율 (%)", value=3.63, step=0.1, min_value=0.0, max_value=20.0, key="fc_base_fee")

            shopping_link_fee_pct = 2.0
            direct_rev = int(ch_monthly_rev * (blog_direct_share / 100.0))
            search_rev = ch_monthly_rev - direct_rev

            fee_if_all_search = int(round(ch_monthly_rev * ((base_pay_fee_pct + shopping_link_fee_pct) / 100.0)))
            actual_blended_fee = int(round(
                direct_rev * (base_pay_fee_pct / 100.0) + search_rev * ((base_pay_fee_pct + shopping_link_fee_pct) / 100.0)
            ))
            saved_fee_by_blog = fee_if_all_search - actual_blended_fee

            f_col1, f_col2, f_col3 = st.columns(3)
            f_col1.metric("🏪 100% 쇼핑 검색 유입 시 추정 수수료", f"{fee_if_all_search:,}원", f"수수료율 {base_pay_fee_pct + shopping_link_fee_pct:.2f}% 가정")
            f_col2.metric(f"📝 블로그·카페 {blog_direct_share}% 유입 시 추정 수수료", f"{actual_blended_fee:,}원", f"-{saved_fee_by_blog:,}원 절감")
            f_col3.metric("🎉 직접 유입으로 아낀 월 추정 수수료", f"+{saved_fee_by_blog:,}원 / 월", f"1년 환산 +{saved_fee_by_blog * 12:,}원")

            st.markdown("---")
            st.markdown(f"#### 🏷️ 2. 목표 마진 역산 & 심리적 단수 가격 · 가격대 필터 맞춤 설계기 *(연동: `{G_SHORT_NAME}`)*")
            def_sim_coupon = 0 if G_MIN_P > 0 else 1000
            def_sim_target = max(500, int(round(max(g_est_net, 3000) / 500.0) * 500))
            sim_c1, sim_c2, sim_c3, sim_c4 = st.columns(4)
            with sim_c1:
                sim_w_cost = st.number_input("1️⃣ 도매 공급원가 (원)", value=max(0, int(G_W_PRICE)), step=500, min_value=0, key=_gk("sim_w"))
            with sim_c2:
                sim_ship_subsidy = st.number_input("2️⃣ 배송비 부담금 (원, 무료배송 시 입력)", value=max(0, int(G_SHIP)), step=100, min_value=0, key=_gk("sim_ship"))
            with sim_c3:
                sim_coupon = st.number_input("3️⃣ 스토어 할인 쿠폰액 (원)", value=def_sim_coupon, step=500, min_value=0, key=_gk("sim_coupon"))
            with sim_c4:
                sim_target_profit = st.number_input("4️⃣ 개당 목표 순수익 (원)", value=def_sim_target, step=500, min_value=0, key=_gk("sim_target"))

            fee_ratio = ledger_fee_rate / 100.0
            denom = max(1.0 - fee_ratio, 0.01)
            required_actual_pay = max(0, int(round((sim_w_cost + sim_ship_subsidy + sim_target_profit) / denom, -2)))
            recommended_list_price = required_actual_pay + sim_coupon
            bep_price = max(0, int(round((sim_w_cost + sim_ship_subsidy) / denom, -1)))

            thousand_base = (required_actual_pay // 1000) * 1000
            psych_opt1 = (thousand_base - 100) if (thousand_base - 100 > bep_price) else (thousand_base + 900)
            decade_bracket = ((required_actual_pay // 10000) * 10000) - 200
            if decade_bracket <= bep_price:
                decade_bracket = ((required_actual_pay // 10000 + 1) * 10000) - 200

            p1_net = psych_opt1 - sim_w_cost - sim_ship_subsidy - int(round(psych_opt1 * fee_ratio))
            p3_net = decade_bracket - sim_w_cost - sim_ship_subsidy - int(round(decade_bracket * fee_ratio))

            res_c1, res_c2, res_c3 = st.columns(3)
            res_c1.info(
                f"🎯 **[정석 역산가] 실결제가 `{required_actual_pay:,}원`**\n\n"
                f"- 스토어 등록가(쿠폰포함): **{recommended_list_price:,}원**\n"
                f"- 개당 목표 순수익: **{sim_target_profit:,}원** (손익분기점: ~{bep_price:,}원)"
            )
            res_c2.success(
                f"🔥 **[심리적 단수가격 추천] 실결제가 `{psych_opt1:,}원`**\n\n"
                f"- 스토어 등록가(쿠폰포함): **{psych_opt1 + sim_coupon:,}원**\n"
                f"- 끝자리 900원 구성 (예상 순수익: **{p1_net:,}원**)"
            )
            res_c3.warning(
                f"🏆 **[네이버 가격필터 공략가] 실결제가 `{decade_bracket:,}원`**\n\n"
                f"- 스토어 등록가(쿠폰포함): **{decade_bracket + sim_coupon:,}원**\n"
                f"- 앞자리 만원대 필터 공략 (예상 순수익: **{p3_net:,}원**)"
            )

            if G_MIN_P > 0:
                min_warns = []
                if required_actual_pay < G_MIN_P:
                    min_warns.append(f"정석 역산가({required_actual_pay:,}원)")
                if psych_opt1 < G_MIN_P:
                    min_warns.append(f"심리 단수가({psych_opt1:,}원)")
                if decade_bracket < G_MIN_P:
                    min_warns.append(f"필터 공략가({decade_bracket:,}원)")
                if min_warns:
                    st.error(f"🚨 **[판매준수가 {G_MIN_P:,}원 미만 주의]** " + ", ".join(min_warns) + " — 실제 판매·쿠폰 적용 시 준수가 이상으로 유지하세요.")
                else:
                    st.success(f"🛡️ **[판매준수가 {G_MIN_P:,}원 통과]** 계산된 추천 실결제가 3종 모두 준수가 이상입니다.")

            st.markdown("---")
            st.markdown(f"#### 🎯 3. 네이버 쇼핑검색광고 손익분기 ROAS & 최대 클릭당 입찰가(Max CPC) 계산기 *(연동: `{G_SHORT_NAME}`)*")
            ro1, ro2, ro3 = st.columns(3)
            with ro1:
                ad_prod_price = st.number_input("광고할 상품 판매가 (원)", value=max(0, int(G_S_PRICE if G_S_PRICE > 0 else required_actual_pay)), step=500, min_value=0, key=_gk("ad_p"))
            with ro2:
                ad_unit_margin = st.number_input("광고비 제외 개당 순마진 (원)", value=max(0, int(g_est_net if G_HAS_PROD else sim_target_profit)), step=500, min_value=0, key=_gk("ad_m"))
            with ro3:
                ad_conv_rate = st.number_input("예상 구매전환율 (%, 통상 2.0 ~ 4.0%)", value=2.5, step=0.5, min_value=0.1, max_value=100.0, key=_gk("ad_cvr"))

            if ad_unit_margin > 0 and ad_prod_price > 0:
                bep_roas_txt = f"{(ad_prod_price / ad_unit_margin * 100):.0f}%"
                max_cpc = int(ad_unit_margin * (ad_conv_rate / 100.0))
                rec_cpc = int(max_cpc * 0.65)
            else:
                bep_roas_txt = "산출 불가"
                max_cpc = 0
                rec_cpc = 0

            rc1, rc2, rc3 = st.columns(3)
            rc1.metric("🚨 손익분기 최소 ROAS", bep_roas_txt, "이 수준 미만이면 적자 위험")
            rc2.metric("🛑 손익분기 최대 클릭단가 (Max CPC)", f"{max_cpc:,}원", f"전환율 {ad_conv_rate}% 기준 추정치")
            rc3.metric("✅ 수익 확보 참고 입찰가", f"{rec_cpc:,}원", "순마진 약 35% 보존 가정")

            st.markdown("---")
            st.markdown("#### 💳 4. 위탁판매 '선결제 운전자금(돈 묶임 방지)' & 캐시플로우 시뮬레이터")
            st.caption("선택 상품의 발주 원가+배송비를 기본값으로 채웠습니다. 여러 상품을 섞어 파실 때는 스토어 평균 발주액으로 조정하세요.")
            cf1, cf2, cf3 = st.columns(3)
            with cf1:
                daily_avg_orders = st.number_input("하루 평균 예상 주문 건수 (건/일)", value=10, step=5, min_value=1, key=_gk("cf_orders"))
            with cf2:
                def_avg_unit = max(1000, int(G_W_PRICE + G_SHIP)) if G_HAS_PROD else 15000
                avg_wholesale_unit = st.number_input("주문 1건당 평균 도매 발주원가+택배비 (원)", value=def_avg_unit, step=1000, min_value=0, key=_gk("cf_unit"))
            with cf3:
                settle_cycle_days = st.slider("네이버 정산 입금까지 평균 소요일 (빠른정산 약 3일 / 일반 약 8~10일)", min_value=2, max_value=15, value=8, key="cf_days")

            daily_outflow = daily_avg_orders * avg_wholesale_unit
            required_working_capital = daily_outflow * settle_cycle_days
            safety_capital = int(required_working_capital * 1.3)

            cfc1, cfc2, cfc3 = st.columns(3)
            cfc1.metric("💸 하루 도매처 선결제 발주액", f"{daily_outflow:,}원 / 일")
            cfc2.metric(f"⏳ 정산 전 묶이는 돈 ({settle_cycle_days}일 기준)", f"{required_working_capital:,}원")
            cfc3.metric("🛡️ 권장 안전 운전자금 (여유분 +30%)", f"{safety_capital:,}원", "통장 잔고 또는 사업자 카드 한도 참고치")

            st.markdown("---")
            st.markdown("#### 🏦 5. 간이과세자 / 일반과세자 예상 부가세 & 세금 적립금 참고 계산기")
            st.caption("※ 단순 적립금 추정용 참고치이며, 실제 세액은 적격증빙(세금계산서·사업용카드) 인정 범위, 부가가치율·공제 요건, 소득구간 및 현행 세법에 따라 달라지므로 신고 시 홈택스·세무사 확인을 권장합니다.")
            tx1, tx2, tx3 = st.columns(3)
            with tx1:
                tax_type = st.radio("사업자 과세 유형 선택", ["간이과세자 (소매업 부가가치율 15% 가정)", "일반과세자 (매출세액 - 매입세액 단순화)"], key="tx_type")
            with tx2:
                tax_rev = st.number_input("정산 기간 총 매출액 (원, VAT포함 가정)", value=max(0, int(total_rev)), step=100000, min_value=0, key="tx_rev")
            with tx3:
                tax_purchase = st.number_input("정산 기간 세금계산서 매입 합계 (원가+배송+수수료+광고)", value=max(0, int(total_expense)), step=100000, min_value=0, key="tx_purch")

            if "간이" in tax_type:
                est_vat = max(0, int(round(tax_rev * 0.015 - (tax_purchase / 1.1) * 0.005)))
            else:
                est_vat = max(0, int(round((tax_rev - tax_purchase) / 11.0)))

            est_income_tax_reserve = max(0, int(round((tax_rev - tax_purchase - est_vat) * 0.066)))
            tk1, tk2, tk3 = st.columns(3)
            tk1.metric("🧾 예상 부가가치세 (단순 추정)", f"~{est_vat:,}원")
            tk2.metric("🏦 종합소득세 대비 적립 참고액 (6.6% 가정)", f"~{est_income_tax_reserve:,}원")
            tk3.metric("💰 세금 통장에 미리 빼둘 참고 총액", f"~{est_vat + est_income_tax_reserve:,}원")

        with sub_f5:
            st.subheader("📊 구글 시트 원본 데이터 & 바로가기")
            st.markdown(f"👉 **[여기를 클릭해 내 구글 시트(상품관리 및 월별 수익장부) 바로 열기]({SHEET_BASE_URL}/edit)**")
            if G_HAS_PROD:
                st.info(f"📌 현재 사이드바 선택 상품: **행 인덱스 {G_IDX}** · `{G_NAME}`")
            display_raw = [c for c in df.columns if not c.endswith("_num") and c not in ("상품선택", "메모_str")]
            st.dataframe(df[display_raw], use_container_width=True)
            if not df_monthly_raw.empty:
                st.dataframe(df_monthly_raw, use_container_width=True)
            else:
                st.caption("월별_수익지출_요약 탭이 비어 있거나 아직 연동되지 않았습니다.")

except Exception as e:
    st.error(f"앱 실행 중 오류가 발생했습니다. 상세 에러: {e}")
