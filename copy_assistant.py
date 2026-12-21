import base64
import hashlib
import json
import re
import time
from io import BytesIO
import requests
import streamlit as st

SHIP_OPTIONS = ["무료배송", "오늘출발", "당일발송", "특가할인", "사은품증정"]
RATING_OPTIONS = ["⭐⭐⭐", "⭐⭐⭐⭐", "⭐⭐⭐⭐⭐"]
THEME_OPTIONS = [
    "네이버 그린 (#03c75a)",
    "다크 네이비 (#1e3a8a)",
    "코랄 레드 (#e11d48)",
    "모던 블랙 (#18181b)",
    "퍼플 라벤더 (#6d28d9)",
]

BUNDLE_OPTIONS = [
    "자동 감지 (상품명·사진 기준)",
    "단품 (1종)",
    "동일 제품 2세트 (수량 2배 표기 · 1+1 주의)",
    "서로 다른 제품 조합 세트 (구성 1 · 구성 2 분리)",
]
BUNDLE_CODE_MAP = {
    BUNDLE_OPTIONS[0]: "auto",
    BUNDLE_OPTIONS[1]: "single",
    BUNDLE_OPTIONS[2]: "double",
    BUNDLE_OPTIONS[3]: "combo",
}
BUNDLE_CODE_TO_IDX = {
    "auto": 0,
    "single": 1,
    "double": 2,
    "combo": 3,
}

REVIEW_PLACEHOLDERS = {
    "rev1_user": "[실구매 후기 입력용] 구매 옵션·작성자",
    "rev1_text": "실제 구매자 리뷰가 쌓인 뒤 맛·마감·배송 등 원문 핵심 문장을 직접 옮겨 적으세요.",
    "rev2_user": "[실구매 후기 입력용] 한달사용기 등",
    "rev2_text": "실제 후기 없이 임의로 작성한 리뷰를 게시하지 않도록 주의하세요.",
    "rev3_user": "[실구매 후기 입력용] 재구매 후기 등",
    "rev3_text": "리뷰가 아직 없다면 ①·②·④·⑤번 템플릿 사용을 권장합니다.",
}


def _clean_text(val, max_len=140):
    if val is None:
        return ""
    s = str(val).replace("<", "").replace(">", "").replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:max_len]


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
    m_mult = re.search(r"판매준수가[^0-9]*[0-9,]+\s*[×xX*]\s*\d+\s*=\s*([0-9,]+)", memo_str)
    if m_mult:
        min_price = int(m_mult.group(1).replace(",", ""))
    else:
        m_single = re.search(r"(?:판매준수가|준수가)\s*[:：]?\s*([0-9,]+)\s*원", memo_str)
        if m_single:
            min_price = int(m_single.group(1).replace(",", ""))

    bundle_unverified = "합배송 미확인" in memo_str
    manual_stock_check = any(k in memo_str for k in ["수동 재고 확인", "도매의신", "로그인"])
    tax_type = "과세" if "과세" in combined else ("면세" if "면세" in combined else "")

    return {
        "origin": origin,
        "cutoff": cutoff,
        "shelf_life": shelf_life,
        "volume": volume,
        "min_price": min_price,
        "bundle_unverified": bundle_unverified,
        "manual_stock_check": manual_stock_check,
        "tax_type": tax_type,
        "ship_cost": int(ship_cost or 0),
    }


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


def _append_bundle_cautions(cautions, eff_mode):
    if eff_mode == "combo":
        items = [
            "조합 세트 고시: [구성 1] / [구성 2]별로 식품유형·품목보고번호·원재료·알레르기·영양정보·소비기한·업소명을 각각 분리 기재하세요.",
            "출고 형태 확인: 실제 한 박스 합포장인지 구성품별 개별 박스 발송인지 확인해 상세 상단에 안내하고, 병+캔 등 파손·무게에 따른 배송비 중복 부과 여부를 장바구니에서 체크하세요.",
            "준수가·품절 관리: 판매준수가는 구성품 준수가 합산 기준으로 유지하고, 시트 메모 열에 보조 구성품 URL을 함께 적어 스캔 대상으로 관리하세요.",
        ]
    elif eff_mode == "double":
        items = [
            "`1+1` 표기 주의: 무료증정 행사가 아닌 합산 2세트라면 소비자 오인 소지가 있어 `2세트 구성` / `총 OO개 실속 세트`로 표기하는 편이 일반적으로 안전합니다.",
            "판매준수가 합산: 쿠폰 적용 후 최종 실결제가가 `단품 준수가 × 2` 미만으로 내려가지 않게 설정하세요.",
            "배송비 확인: 2세트 주문 시 도매처 배송비(1회 합배송 vs 수량별 반복 부과)를 장바구니에서 미리 확인하세요.",
        ]
    else:
        items = []

    for msg in items:
        if msg not in cautions:
            cautions.append(msg)
    return cautions


def build_rule_draft(p_name, memo_str, s_price, ship_cost=0, bundle_mode="auto"):
    eff_mode = detect_bundle_mode(p_name, memo_str) if bundle_mode == "auto" else bundle_mode
    cat = detect_category(p_name, memo_str)
    facts = _extract_facts(p_name, memo_str, ship_cost)

    ship_tag = "당일발송" if facts["cutoff"] else "무료배송"
    vol_str = facts["volume"] if facts["volume"] else "상세페이지 용량·수량 참조"
    origin_str = facts["origin"] if facts["origin"] else "상세페이지 원산지 표기 확인"
    cutoff_str = facts["cutoff"] if facts["cutoff"] else "도매처 출고 마감 시간 확인 필요"
    shelf_str = facts["shelf_life"] if facts["shelf_life"] else "입고분 소비기한 상세 확인"

    if facts["min_price"] > 0:
        coupon_line = f"쿠폰 적용 시 실결제가가 준수가({facts['min_price']:,}원) 밑으로 내려가지 않도록 설정"
    else:
        coupon_line = "스토어 알림받기 쿠폰·배송 조건은 마진 확인 후 입력"

    cautions = []
    if "식품" in cat:
        cautions.append("식품 필수고시 6항목(식품유형·원재료·소비기한·알레르기·보관법·영양성분)을 도매처 표기 기준으로 직접 입력하세요.")
        cautions.append("일반식품 문구에 기능성·질병 표현(혈관·콜레스테롤·다이어트·면역력 등)을 쓰지 마세요.")
        cautions.append("실존 브랜드 상품은 온라인 판매 및 이미지 사용 허용 여부를 먼저 확인하세요.")
    if facts["min_price"] > 0:
        cautions.append(f"판매준수가 {facts['min_price']:,}원 확인됨: 할인·쿠폰 적용 후 실결제가가 준수가 미만이면 공급 제한 위험이 있습니다.")
    if facts["bundle_unverified"]:
        cautions.append("합배송 미확인 태그가 있습니다. 장바구니에서 배송비 1회 부과 여부를 먼저 확인하세요.")
    if facts["manual_stock_check"]:
        cautions.append("폐쇄형/로그인 도매처 상품은 자동 품절 감지가 제한될 수 있어 주기적 수동 확인이 필요합니다.")
    cautions = _append_bundle_cautions(cautions, eff_mode)

    if cat == "가공식품 · 오일/통조림 조합세트":
        base = {
            "p_sub": "오일과 통조림 반찬을 한 번에 챙기는 집밥·선물 조합 세트",
            "badge_text": "🎁 인기 조합 선물세트",
            "feat1": "오일+통조림 2종 구성으로 명절·집들이·가정용 활용에 적합",
            "feat2": "구이·찌개·샐러드·볶음 등 일상 식탁 메뉴에 바로 활용",
            "feat3": "구성품별 상세 표기(원재료·알레르기·소비기한)를 각각 분리 안내",
            "spec_label1": "세트 구성",
            "spec_val1": "구성 1·구성 2 각 사진/상세 확인",
            "spec_label2": "소비기한 / 발송",
            "spec_val2": f"구성품별 상이 / {cutoff_str}",
            "comp_criteria1": "구성 다양성",
            "comp_bad1": "단품별 따로 주문 시 배송비 부담",
            "comp_good1": "오일+통조림 조합 한 번에 준비",
            "comp_criteria2": "표시정보 안내",
            "comp_bad2": "세트라 성분·알레르기 표기 혼동",
            "comp_good2": "[구성 1]·[구성 2] 항목별 분리 고시",
            "comp_criteria3": "출고 · 포장",
            "comp_bad3": "발송 방식 안내 누락",
            "comp_good3": "합포장/개별출고 여부 사전 확인 안내",
            "q1_text": "구성품이 한 박스로 같이 오나요?",
            "a1_text": "도매처 출고 조건(합포장 또는 개별 박스 분리 발송)을 확인해 기재하세요.",
            "q2_text": "구성품별 원재료와 알레르기 정보는?",
            "a2_text": "상세 하단 [구성 1] / [구성 2] 상품정보제공고시를 각각 확인해 주세요.",
            "q3_text": "언제 발송되나요?",
            "a3_text": f"{cutoff_str} (구성품 재고 변동 시 사전 안내).",
            "promo_headline": "🎁 실속 오일+통조림 조합 구성",
            "stock_limit": "구성품 중 1종이라도 품절 시 발송이 중단될 수 있습니다.",
            "naver_points": [
                "상단 구성 요약: [구성 1] 제품명·용량과 [구성 2] 제품명·용량을 나란히 표기",
                "활용 제안: 샐러드/구이/찌개 등 두 구성품을 함께 쓰는 일상 식탁 예시",
                "필수 분리 고시: 두 제품 정보를 섞지 말고 [구성 1] / [구성 2] 블록으로 나눠 모두 기재",
                "발송·주의 안내: 합포장 또는 개별 발송 여부, 병·캔 파손 주의, 부정불량식품 신고 1399",
            ],
        }
    elif cat == "일반식품 · 오일류":
        base = {
            "p_sub": "고소한 풍미로 샐러드·구이·일상 요리에 두루 쓰기 좋은 오일 구성",
            "badge_text": "🍽️ 홈쿡 · 선물용 추천 구성",
            "feat1": f"{vol_str} 구성으로 가정용 보관 및 선물용 활용에 적합",
            "feat2": "샐러드 드레싱·마무리 오일·볶음 등 다양한 요리에 간편 활용",
            "feat3": "직사광선을 피해 서늘한 곳에 보관하는 기본 보관법 안내 권장",
            "spec_label1": "용량·구성 / 원산지",
            "spec_val1": f"{vol_str} / {origin_str}",
            "spec_label2": "소비기한 / 발송",
            "spec_val2": f"{shelf_str} / {cutoff_str}",
            "comp_criteria1": "구성 · 휴대/보관성",
            "comp_bad1": "용량·포장 상태 확인이 번거로운 일반 구성",
            "comp_good1": f"{vol_str} 실속·선물 겸용 패키지",
            "comp_criteria2": "표시정보 안내",
            "comp_bad2": "원재료·소비기한 안내가 누락되기 쉬움",
            "comp_good2": "원재료·보관법·소비기한 기준을 상세에 명확 표기",
            "comp_criteria3": "배송 · 포장 확인",
            "comp_bad3": "출고 일정 파악이 어려움",
            "comp_good3": cutoff_str,
            "q1_text": "어떤 요리에 잘 어울리나요?",
            "a1_text": "샐러드·빵 찍어 먹기·파스타·가벼운 구이 등 도매처 권장 용도에 맞춰 활용하세요.",
            "q2_text": "보관은 어떻게 하나요?",
            "a2_text": "직사광선과 고온을 피해 서늘한 실온에 보관하고 개봉 후 가급적 빠르게 드시는 것을 권장합니다.",
            "q3_text": "소비기한과 알레르기 정보는 어디서 보나요?",
            "a3_text": "상세페이지 내 상품정보제공고시 및 제품 라벨 표기를 확인해 주세요.",
            "promo_headline": "🍳 집밥·선물용 오일 구성 안내",
            "stock_limit": "입고 수량 및 공급처 재고 상황에 따라 조기 품절될 수 있습니다.",
            "naver_points": [
                "상단 핵심: 용량·병수/포수({vol})와 선물세트·스틱형 여부를 한 줄로 요약".format(vol=vol_str),
                "요리 활용 섹션: 샐러드, 토스트, 파스타 등 일상 메뉴 예시(효능 표현 제외)",
                "보관·주의사항: 병 파손 주의, 서늘한 곳 보관, 개봉 후 빠른 섭취 안내",
                "필수 텍스트 표기: 식품유형·원재료명 및 함량·소비기한·영양성분·알레르기·부정불량식품 신고 1399",
            ],
        }
    elif "가공식품" in cat:
        base = {
            "p_sub": "든든한 집밥 반찬·캠핑·비상식량·선물용으로 넉넉한 구성",
            "badge_text": "🥫 실속 쟁임 · 선물세트 구성",
            "feat1": f"{vol_str} 넉넉한 구성으로 자취·가족 반찬 및 선물용에 적합",
            "feat2": "구이·찌개·볶음밥·도시락 반찬 등 다양한 집밥 메뉴에 간편 활용",
            "feat3": "실온 보관이 편리한 패키지 구성 (개봉 후 냉장 보관 안내 필수)",
            "spec_label1": "용량·구성 / 원산지",
            "spec_val1": f"{vol_str} / {origin_str}",
            "spec_label2": "소비기한 / 발송",
            "spec_val2": f"{shelf_str} / {cutoff_str}",
            "comp_criteria1": "구성 수량",
            "comp_bad1": "낱개 구매로 반복 배송비 부담",
            "comp_good1": f"{vol_str} 한 번에 챙기는 넉넉한 세트",
            "comp_criteria2": "활용도",
            "comp_bad2": "단순 반찬 1회분 수준",
            "comp_good2": "구이·찌개·볶음밥·선물용까지 폭넓은 활용",
            "comp_criteria3": "출고 · 안내",
            "comp_bad3": "발송 일정 및 보관 안내 미흡",
            "comp_good3": cutoff_str,
            "q1_text": "개봉 전·후 보관은 어떻게 하나요?",
            "a1_text": "개봉 전 서늘한 실온 보관, 개봉 후에는 밀폐 용기에 옮겨 냉장 보관 후 가급적 빨리 섭취하세요.",
            "q2_text": "알레르기 유발물질은 무엇인가요?",
            "a2_text": "돼지고기·닭고기·대두·밀 등 실제 라벨 및 상품정보제공고시에 적힌 유발물질을 반드시 기재하세요.",
            "q3_text": "배송은 얼마나 걸리나요?",
            "a3_text": f"{cutoff_str} (택배사 사정에 따라 변동 가능).",
            "promo_headline": "🥫 든든한 쟁임·선물 세트 안내",
            "stock_limit": "공급처 재고 소진 시 일시 품절 또는 구성 변경될 수 있습니다.",
            "naver_points": [
                "상단 핵심: 캔/봉 용량과 총 수량({vol}) 및 1회 선물/쟁임 장점 요약".format(vol=vol_str),
                "레시피 활용: 구이, 김치찌개, 계란볶음밥 등 실생활 조리 사진·설명 배치",
                "보관·안전: 캔 뚜껑 손 베임 주의, 개봉 후 밀폐 냉장 보관 안내",
                "필수 텍스트 표기: 식품유형·원재료(육류 함량·원산지)·알레르기·소비기한·영양성분·1399 신고 안내",
            ],
        }
    elif "일반식품" in cat:
        base = {
            "p_sub": "일상 속 간편하게 즐기기 좋고 선물 구성으로도 무난한 식품",
            "badge_text": "🎁 데일리 · 선물 추천 구성",
            "feat1": f"{vol_str} 구성으로 가족·지인 나눔 및 보관에 편리",
            "feat2": "맛·향·간편한 섭취 방법 중심으로 직관적 소개 권장",
            "feat3": "직사광선 회피 보관 및 소비기한 상세 확인 안내",
            "spec_label1": "용량·구성 / 원산지",
            "spec_val1": f"{vol_str} / {origin_str}",
            "spec_label2": "소비기한 / 발송",
            "spec_val2": f"{shelf_str} / {cutoff_str}",
            "comp_criteria1": "구성 · 가성비",
            "comp_bad1": "용량 대비 단품 구매 번거로움",
            "comp_good1": f"{vol_str} 실속 구성",
            "comp_criteria2": "정보 투명성",
            "comp_bad2": "성분·소비기한 확인 어려움",
            "comp_good2": "상세 고시·라벨 표기 기준 명확 안내",
            "comp_criteria3": "출고 일정",
            "comp_bad3": "일정 불확실",
            "comp_good3": cutoff_str,
            "q1_text": "어떻게 보관해야 하나요?",
            "a1_text": "제품 라벨 및 도매처 상세에 표기된 보관방법(실온/냉장/냉동)을 준수해 주세요.",
            "q2_text": "알레르기 주의사항이 있나요?",
            "a2_text": "상세페이지 상품정보제공고시의 알레르기 유발물질 항목을 꼭 확인해 주세요.",
            "q3_text": "출고는 언제 되나요?",
            "a3_text": cutoff_str,
            "promo_headline": "🎁 데일리 · 선물용 식품 구성 안내",
            "stock_limit": "공급처 재고 상황에 따라 조기 품절될 수 있습니다.",
            "naver_points": [
                "용량·수량({vol}) 및 포장 형태(개별 포장/선물 박스 등) 사진 강조".format(vol=vol_str),
                "맛·향·섭취 상황 위주 설명(질병 예방·건강기능성 오인 표현 제외)",
                "필수 텍스트 표기: 식품유형·원재료·알레르기·소비기한·보관법·영양성분·1399 신고 안내",
            ],
        }
    elif cat == "캠핑·피크닉·레저":
        base = {
            "p_sub": "야외 나들이·캠핑·베란다 홈캠핑에 간편하게 챙기는 실용 아이템",
            "badge_text": "⛺ 캠핑 · 피크닉 추천",
            "feat1": "설치·정리 동선을 줄여 초보자도 부담 없이 쓰기 좋은 구조",
            "feat2": "보관·휴대 사이즈 및 무게를 상세 수치 기준으로 명확 안내",
            "feat3": "야외뿐만 아니라 실내·차박·피크닉 등 다용도 활용",
            "spec_label1": "규격 / 소재",
            "spec_val1": "[도매처 상세 사이즈·무게·소재 입력]",
            "spec_label2": "구성품 / 발송",
            "spec_val2": f"본품 및 동봉 구성 상세 확인 / {cutoff_str}",
            "comp_criteria1": "설치 · 휴대성",
            "comp_bad1": "무겁고 부피가 커 이동이 불편",
            "comp_good1": "간편 접이·휴대 구성 (상세 규격 확인)",
            "comp_criteria2": "활용 범위",
            "comp_bad2": "특정 장소에서만 제한적 사용",
            "comp_good2": "캠핑·피크닉·차박·실내 겸용",
            "comp_criteria3": "출고 · 안내",
            "comp_bad3": "공정 특성 안내 부족",
            "comp_good3": "스크래치·사용 흔적 기준 사전 안내",
            "q1_text": "초보자도 쉽게 설치할 수 있나요?",
            "a1_text": "복잡한 공구 없이 간단히 세팅하는 구조인지 도매처 상세를 확인해 작성하세요.",
            "q2_text": "야외 사용 후 단순변심 반품이 되나요?",
            "a2_text": "야외 사용 흔적·조립 자국이 남으면 단순변심 반품이 제한됩니다.",
            "q3_text": "언제 발송되나요?",
            "a3_text": cutoff_str,
            "promo_headline": "⛺ 시즌 나들이·캠핑 준비 아이템 안내",
            "stock_limit": "시즌 수요 집중 시 조기 품절될 수 있습니다.",
            "naver_points": [
                "사용 장면 사진: 캠핑장·한강 피크닉·베란다 등 실제 쓰임새",
                "규격·무게·내하중 수치와 파우치 포함 여부 명확 표기",
                "클레임 방어: 원목 옹이·금속 미세 스크래치·야외 사용 후 반품 불가 기준",
            ],
        }
    elif cat == "소형가전·디지털·차량용":
        base = {
            "p_sub": "일상·출퇴근·차량 안에서 간편하게 챙기는 실용 디지털 아이템",
            "badge_text": "⚡ 데일리 · 차량용 실용템",
            "feat1": "사용법이 직관적이라 부담 없이 활용하기 좋은 데일리 사양",
            "feat2": "KC 전기용품/전파인증 번호를 도매처 상세 확인 후 정확 표기",
            "feat3": "초기 불량 확인 방법 및 권장 어댑터(정격) 사용 안내 포함",
            "spec_label1": "주요 스펙 / 인증",
            "spec_val1": "[용량·전압·KC인증번호 도매처 확인 입력]",
            "spec_label2": "구성품 / 발송",
            "spec_val2": f"본품 및 케이블 등 상세 확인 / {cutoff_str}",
            "comp_criteria1": "인증 · 안전성",
            "comp_bad1": "인증 표기 누락 제품 주의",
            "comp_good1": "KC·전파인증 확인 후 등록 (번호 기재)",
            "comp_criteria2": "편의성",
            "comp_bad2": "복잡한 조작과 관리",
            "comp_good2": "일상·차량에서 손쉬운 사용",
            "comp_criteria3": "AS · 교환 안내",
            "comp_bad3": "불량 대응 기준 모호",
            "comp_good3": "초기 불량 시 사진·영상 확인 후 교환 절차 안내",
            "q1_text": "충전 어댑터는 어떤 것을 써야 하나요?",
            "a1_text": "도매처 권장 정격 전압(예: 5V 1~2A)을 확인해 기재하고 고속충전 주의 여부를 안내하세요.",
            "q2_text": "KC인증 대상 제품인가요?",
            "a2_text": "배터리·USB·무선 제품은 제품안전정보센터·전파연구원에서 인증번호 유효 여부를 꼭 조회하세요.",
            "q3_text": "초기 불량 시 어떻게 접수하나요?",
            "a3_text": "폐기하지 마시고 작동 사진·영상을 네이버 톡톡으로 보내주시면 확인 후 교환 안내해 드립니다.",
            "promo_headline": "⚡ 실용 소형가전·차량용 구성 안내",
            "stock_limit": "재고 소진 시 입고까지 시일이 소요될 수 있습니다.",
            "naver_points": [
                "핵심 스펙 표: 배터리 용량·무게·충전 방식·연속 사용시간 (도매처 표기 기준)",
                "인증 표기: KC 안전확인·적합등록 번호 및 모델명 일치 여부 확인",
                "주의사항: 권장 충전기 안내, 개봉·사용 흔적 시 단순변심 반품 제한",
            ],
        }
    else:
        base = {
            "p_sub": "공간 활용과 실용성을 함께 챙긴 데일리 라이프스타일 아이템",
            "badge_text": "✨ 데일리 실용 추천",
            "feat1": "인테리어·수납·일상 사용에 두루 어울리는 깔끔한 디자인",
            "feat2": "실제 사이즈·재질·동봉 구성품을 상세 수치 기준으로 안내",
            "feat3": "모니터 해상도·측정 방식에 따른 오차 안내로 반품 분쟁 예방",
            "spec_label1": "소재 / 규격",
            "spec_val1": "[도매처 상세 소재·사이즈·색상 입력]",
            "spec_label2": "구성품 / 발송",
            "spec_val2": f"본품 상세 참조 / {cutoff_str}",
            "comp_criteria1": "디자인 · 활용",
            "comp_bad1": "특정 공간에만 치우친 구성",
            "comp_good1": "다양한 생활 공간에 어울리는 실용 구성",
            "comp_criteria2": "정보 안내",
            "comp_bad2": "사이즈·재질 설명 부족",
            "comp_good2": "규격·구성·취급 주의사항 명확 표기",
            "comp_criteria3": "출고 · 교환",
            "comp_bad3": "일정 및 교환 기준 모호",
            "comp_good3": cutoff_str,
            "q1_text": "사이즈나 색상이 사진과 다를 수 있나요?",
            "a1_text": "측정 방식에 따른 1~3cm 오차와 화면 해상도에 따른 색상 차이가 있을 수 있습니다.",
            "q2_text": "단순변심 교환·반품 기준은?",
            "a2_text": "수령 후 7일 이내 미사용·미훼손 상태에 한해 가능하며 왕복 배송비가 발생합니다.",
            "q3_text": "언제 출고되나요?",
            "a3_text": cutoff_str,
            "promo_headline": "✨ 생활 실용 추천 아이템 안내",
            "stock_limit": "공급처 재고 상황에 따라 조기 품절될 수 있습니다.",
            "naver_points": [
                "대표 용도 및 설치·수납 전/후 활용 예시 배치",
                "정확한 가로·세로·높이 치수와 구성품 목록 표기",
                "교환·반품 안내 및 주의사항 텍스트로 작성",
            ],
        }

    # 동일 제품 2세트 / 조합 세트 공통 보정 (규칙 기반)
    if eff_mode == "double":
        base["p_sub"] = "넉넉한 2세트 실속 구성으로 가족·지인 나눔과 쟁임에 적합"
        base["badge_text"] = "📦 2세트 실속 구성"
        base["promo_headline"] = "📦 넉넉한 2세트 구성 안내"
        base["feat1"] = f"단품({vol_str}) × 2세트 구성으로 총 수량을 미리 확인해 기재"
        if "2세트 총 수량(예: 단품×2)" not in " ".join(base["naver_points"]):
            base["naver_points"].insert(0, "상단 표기: `1+1` 대신 `2세트 구성 / 총 OO개(총 OO g)`로 명확히 표기")
    elif eff_mode == "combo" and cat != "가공식품 · 오일/통조림 조합세트":
        base["badge_text"] = "🎁 2종 조합 선물세트"
        base["promo_headline"] = "🎁 실속 조합 세트 구성 안내"
        base["naver_points"].insert(0, "필수 분리 고시: [구성 1]과 [구성 2]의 사진·용량·필수 표기를 섞지 말고 블록으로 나눠 작성")
        base["naver_points"].append("발송 형태: 한 박스 합포장인지 구성품별 개별 박스 출고인지 상세 상단에 명시")

    draft = {
        "p_name": p_name,
        "ship_info": ship_tag if ship_tag in SHIP_OPTIONS else "무료배송",
        "coupon_text": coupon_line,
        "category": cat,
        "bundle_mode": eff_mode,
        "bundle_summary": "",
        "source": "rule",
        "img_count": 0,
        "gosi_items": [],
        "gosi_text": "",
        "caution_notes": cautions,
    }
    draft.update(base)
    draft.update(REVIEW_PLACEHOLDERS)
    return draft


def _get_secret(key_name, default=""):
    try:
        return str(st.secrets.get(key_name, default)).strip()
    except Exception:
        return default


def _parse_major_ver(model_id):
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", model_id.lower())
    if not m:
        return 0, 0.0
    ver = float(m.group(1))
    return int(ver), ver


def _model_sort_key(model_id, prefer_lite=True):
    low = model_id.lower()
    major, ver = _parse_major_ver(low)
    is_legacy = 1 if (0 < major < 3) else 0
    is_lite = 0 if "lite" in low else 1
    is_flash = 0 if "flash" in low else 1
    is_preview = 1 if ("preview" in low or "exp" in low or "latest" in low) else 0
    if prefer_lite:
        return (is_legacy, is_lite, is_flash, is_preview, -ver, model_id)
    return (is_legacy, is_flash, is_preview, -ver, is_lite, model_id)


def _pick_fallback_models(selected_model, model_list, dead_models, prefer_lite=True, max_tries=5):
    alive = [m for m in model_list if m not in dead_models]
    pool = sorted(list(dict.fromkeys(alive)), key=lambda m: _model_sort_key(m, prefer_lite=prefer_lite))
    ordered = []

    def _add(m):
        if m and m not in dead_models and m not in ordered:
            ordered.append(m)

    if selected_model:
        _add(selected_model)

    for m in pool:
        major, _ = _parse_major_ver(m)
        if major >= 3 and "lite" in m.lower():
            _add(m)

    for m in pool:
        major, _ = _parse_major_ver(m)
        if major >= 3 and "flash" in m.lower() and "lite" not in m.lower():
            _add(m)

    for m in pool:
        _add(m)

    return ordered[:max_tries]


def _guess_mime(filename, raw_type=""):
    low = (filename or "").lower()
    if low.endswith(".png"):
        return "image/png"
    if low.endswith(".webp"):
        return "image/webp"
    if low.endswith(".jpg") or low.endswith(".jpeg"):
        return "image/jpeg"
    if raw_type and str(raw_type).startswith("image/"):
        return str(raw_type)
    return "image/jpeg"


def _prepare_image_parts(uploaded_files, max_count=4, max_raw_bytes=2_500_000, max_total_bytes=12_000_000):
    parts = []
    warnings = []
    total_raw = 0
    if not uploaded_files:
        return parts, warnings

    if len(uploaded_files) > max_count:
        warnings.append(f"사진은 최대 {max_count}장까지만 함께 분석합니다. 앞쪽 {max_count}장만 사용했습니다.")

    for uf in uploaded_files[:max_count]:
        try:
            raw = uf.getvalue()
            if not raw:
                warnings.append(f"`{uf.name}` 파일이 비어 있어 건너뛰었습니다.")
                continue
            mime = _guess_mime(uf.name, getattr(uf, "type", ""))

            # 2.5MB 초과 파일은 세로로 긴 정보표 글씨가 보존되도록 가로 폭 중심으로만 압축
            if len(raw) > max_raw_bytes:
                try:
                    from PIL import Image, ImageOps

                    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
                    im = Image.open(BytesIO(raw))
                    im = ImageOps.exif_transpose(im)
                    if im.mode in ("RGBA", "LA", "P"):
                        rgba = im.convert("RGBA")
                        bg = Image.new("RGB", rgba.size, (255, 255, 255))
                        bg.paste(rgba, mask=rgba.split()[-1])
                        im = bg
                    else:
                        im = im.convert("RGB")

                    w, h = im.size
                    if h > int(w * 1.8):
                        if w > 1200:
                            im = im.resize((1200, int(h * (1200 / w))), resample)
                    elif max(w, h) > 1600:
                        im.thumbnail((1600, 1600), resample)

                    out = BytesIO()
                    im.save(out, format="JPEG", quality=85, optimize=True)
                    raw = out.getvalue()
                    mime = "image/jpeg"
                except Exception:
                    pass

            if len(raw) > 8_000_000:
                warnings.append(f"`{uf.name}` 용량이 8MB를 초과해 건너뛰었습니다. 정보표 영역만 캡처해 올려 주세요.")
                continue
            if total_raw + len(raw) > max_total_bytes:
                warnings.append(f"`{uf.name}`을 포함하면 전체 요청 용량이 너무 커져 제외했습니다. 정보표 위주로 압축해 올려 주세요.")
                continue

            total_raw += len(raw)
            parts.append({
                "name": uf.name,
                "mime_type": mime,
                "data_b64": base64.b64encode(raw).decode("ascii"),
            })
        except Exception as e:
            warnings.append(f"`{uf.name}` 읽기 실패: {type(e).__name__}")

    return parts, warnings


def fetch_available_gemini_models(api_key, prefer_lite=True):
    if not api_key:
        return [], "API 키가 비어 있습니다."
    try:
        resp = requests.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers={"x-goog-api-key": api_key},
            timeout=(10, 15),
        )
        if resp.status_code != 200:
            return [], f"모델 목록 조회 실패 (HTTP {resp.status_code}): 키 권한이나 유효성을 확인하세요."
        data = resp.json()
        exclude_tokens = ["embedding", "imagen", "veo", "tts", "audio", "aqa", "robotics", "computer-use", "image"]
        models = []
        for m in data.get("models", []):
            methods = m.get("supportedGenerationMethods", [])
            name = str(m.get("name", "")).replace("models/", "")
            low = name.lower()
            if "generateContent" in methods and "gemini" in low and not any(t in low for t in exclude_tokens):
                models.append(name)
        models = sorted(list(dict.fromkeys(models)), key=lambda m: _model_sort_key(m, prefer_lite=prefer_lite))
        if not models:
            return [], "generateContent를 지원하는 Gemini 모델을 찾지 못했습니다."
        return models, ""
    except Exception as e:
        return [], f"모델 조회 중 통신 오류: {type(e).__name__}"


def ping_gemini_model(api_key, model_id, timeout_sec=12):
    t0 = time.time()
    try:
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"
        resp = requests.post(
            endpoint,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={"contents": [{"parts": [{"text": "OK"}]}]},
            timeout=(8, int(timeout_sec)),
        )
        elapsed = time.time() - t0
        if resp.status_code == 200:
            return True, f"정상 응답 ({elapsed:.1f}초)", elapsed, resp.status_code
        if resp.status_code == 404:
            return False, "사용 불가(404 · 종료/권한 없음)", elapsed, 404
        if resp.status_code == 503:
            return False, "서버 혼잡(503)", elapsed, 503
        if resp.status_code == 429:
            return False, "호출 한도 초과(429)", elapsed, 429
        if resp.status_code in (401, 403):
            return False, f"키/권한 오류({resp.status_code})", elapsed, resp.status_code
        return False, f"HTTP {resp.status_code}", elapsed, resp.status_code
    except requests.exceptions.ReadTimeout:
        return False, f"시간 초과({timeout_sec}초)", time.time() - t0, 0
    except requests.exceptions.ConnectTimeout:
        return False, "연결 시간 초과", time.time() - t0, 0
    except Exception as e:
        return False, f"오류({type(e).__name__})", time.time() - t0, 0


def _sanitize_memo_for_prompt(memo_str):
    if not memo_str:
        return ""
    s = str(memo_str)
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"공급사\s*[^·\n]+", "", s)
    s = re.sub(r"시장\s*최[저소][^·\n]+", "", s)
    s = re.sub(r"최[저소]\s*기준[^·\n]+", "", s)
    s = re.sub(r"기준\s*순마진[^·\n]+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:400]


def _format_gosi_output(parsed, eff_mode, p_name):
    bundle_summary = _clean_text(parsed.get("bundle_summary", ""), 120)
    raw_items = parsed.get("gosi_items")
    cleaned_items = []

    if isinstance(raw_items, list):
        for idx, it in enumerate(raw_items[:5]):
            if not isinstance(it, dict):
                continue
            label = _clean_text(it.get("label") or f"[구성 {idx + 1}]", 80)
            fields_src = it.get("fields")
            if not isinstance(fields_src, dict):
                fields_src = {k: v for k, v in it.items() if k != "label"}
            fields_clean = {}
            for fk, fv in fields_src.items():
                k_s = _clean_text(fk, 50)
                v_s = _clean_text(fv, 700)
                if k_s and v_s:
                    fields_clean[k_s] = v_s
            if fields_clean:
                cleaned_items.append({"label": label, "fields": fields_clean})

    # 하위 호환: AI가 단일 gosi 객체로 답한 경우
    if not cleaned_items:
        gosi_raw = parsed.get("gosi")
        if isinstance(gosi_raw, dict) and gosi_raw:
            fields_clean = {}
            for gk, gv in gosi_raw.items():
                k_s = _clean_text(gk, 50)
                v_s = _clean_text(gv, 700)
                if k_s and v_s:
                    fields_clean[k_s] = v_s
            if fields_clean:
                lbl = f"[구성 1] {_clean_text(p_name, 50)}"
                cleaned_items.append({"label": lbl, "fields": fields_clean})
        elif isinstance(gosi_raw, str) and gosi_raw.strip():
            cleaned_items.append({
                "label": f"[구성 1] {_clean_text(p_name, 50)}",
                "fields": {"추출 정보": gosi_raw.strip()[:2000]},
            })

    if not cleaned_items:
        return bundle_summary, [], ""

    blocks = []
    if bundle_summary:
        blocks.append(f"[세트 구성 요약] {bundle_summary}")

    for idx, it in enumerate(cleaned_items):
        lines = [f"• {k}: {v}" for k, v in it["fields"].items()]
        if len(cleaned_items) >= 2 or eff_mode == "combo":
            blocks.append(f"=== {it['label']} ===\n" + "\n".join(lines))
        elif eff_mode == "double":
            blocks.append(f"=== [동일 제품 2세트 구성] {it['label']} ===\n" + "\n".join(lines))
        else:
            blocks.append("\n".join(lines))

    return bundle_summary, cleaned_items, "\n\n".join(blocks)


def generate_copy_with_gemini(
    api_key,
    model_id,
    p_name,
    memo_str,
    s_price,
    ship_cost,
    legal_risk_dict,
    read_timeout=50,
    image_parts=None,
    bundle_mode="auto",
):
    eff_mode = detect_bundle_mode(p_name, memo_str) if bundle_mode == "auto" else bundle_mode
    facts = _extract_facts(p_name, memo_str, ship_cost)
    safe_memo = _sanitize_memo_for_prompt(memo_str)
    banned_str = ", ".join(legal_risk_dict.keys()) if legal_risk_dict else ""
    min_price_str = f"{facts['min_price']:,}원" if facts["min_price"] > 0 else "없음"
    ship_opts_json = json.dumps(SHIP_OPTIONS, ensure_ascii=False)
    origin_str = facts["origin"] or "미확인"
    vol_str = facts["volume"] or "미확인"
    shelf_str = facts["shelf_life"] or "미확인"
    cutoff_str = facts["cutoff"] or "미확인"

    if bundle_mode == "combo":
        bundle_instruction = (
            "[세트 유형: 서로 다른 제품 조합 세트]\n"
            "- 서로 다른 제품 2종(또는 3종)을 묶은 조합 세트다.\n"
            "- 홍보 문구(`p_sub`, `feat*`, `comp*`, `q/a`, `naver_points`)는 구성품을 함께 쓰는 세트 활용 관점으로 작성해라.\n"
            "- 절대 두 제품의 식품유형·품목보고번호·원재료·알레르기·영양정보·소비기한·업소명을 하나로 합치지 마라!\n"
            "- `gosi_items` 배열에 `[구성 1] 제품A명`, `[구성 2] 제품B명` (3종이면 `[구성 3]`)처럼 **각 구성품 객체를 따로 분리**해서 넣어라.\n"
            "- 상품명에 2개 제품이 적혀 있는데 첨부 사진에 한쪽 라벨만 있다면, 없는 쪽도 `[구성 2] 해당 제품명` 객체를 만들고 값은 \"확인 필요 (라벨 사진 미첨부)\"로 표시해라.\n"
        )
    elif bundle_mode == "double":
        bundle_instruction = (
            "[세트 유형: 동일 제품 2세트 구성]\n"
            "- 같은 제품 2세트를 묶어 파는 구성이다.\n"
            "- 무료증정 행사가 아닌 합산 2세트이므로 홍보 문구에 `1+1` 표현을 쓰지 말고 `2세트 구성` / `총 OO개 실속 세트`로 작성해라.\n"
            "- 원재료·품목보고번호·100g당 영양정보는 단품과 동일하므로 `gosi_items` 배열에는 객체 1개만 넣고, `내용량 / 구성` 칸에 단품 × 2배 총 수량과 총 중량을 함께 적어라(예: `200g × 9입 × 2세트 = 총 18캔 / 3,600g`).\n"
        )
    elif bundle_mode == "single":
        bundle_instruction = (
            "[세트 유형: 단품 1종]\n"
            "- `gosi_items` 배열에 단품 객체 1개만 넣어 작성해라.\n"
        )
    else:
        bundle_instruction = (
            "[세트 유형: 자동 판단]\n"
            "- 상품명·메모·첨부 사진을 보고 단품 / 동일 제품 2세트 / 서로 다른 제품 조합 세트를 스스로 판단해라.\n"
            "- 서로 다른 제품 2종 이상이면 `gosi_items`에 `[구성 1]`, `[구성 2]`로 반드시 분리해 넣어라.\n"
            "- 동일 제품 2세트(`1+1`, `2세트`)라면 홍보 문구는 `2세트 구성`으로 쓰고, `gosi_items`는 1개만 두되 `내용량 / 구성`을 2배 총량으로 표기해라.\n"
        )

    if image_parts:
        image_block = (
            f"\n[첨부 사진 안내]\n"
            f"- 상품·상세정보표 사진 {len(image_parts)}장이 첨부되어 있다.\n"
            f"- 각 사진 속 제품명, 브랜드, 식품유형, 품목보고번호, 내용량/구성, 원재료명 및 함량, 영양정보, 알레르기 유발물질, 동일 제조시설 주의, 소비기한, 보관방법, 포장재질, 업소명 및 소재지, 반품·교환/고객센터, 기타 주의·신고 안내를 정확히 읽어 `gosi_items` 각 구성품의 `fields`에 원문 그대로 정리해라.\n"
            f"- 비식품(공산품)이라면 사진에서 확인되는 품명·모델명·KC인증번호·규격·재질·제조자·원산지·취급주의사항을 넣어라.\n"
            f"- 사진에서 흐리거나 보이지 않는 항목은 추측하지 말고 \"확인 필요\"로 적어라.\n"
            f"- 중요: 영양정보표에 적힌 '콜레스테롤' 같은 법정 사실 표기는 `gosi_items`에만 그대로 옮겨 적고, 홍보 문구 필드(`p_sub`, `feat*`, `comp_*`, `q/a`, `promo_*`, `naver_points`)에는 효능·건강기능성 표현이나 금지어를 쓰지 마라.\n"
        )
        gosi_schema = """  "bundle_summary": "예: 서로 다른 2종 조합 세트 / 동일 제품 2세트(총 18캔) / 단품",
  "gosi_items": [
    {
      "label": "[구성 1] 실제 제품명",
      "fields": {
        "제품명 / 브랜드": "사진에서 읽은 값 (없으면 확인 필요)",
        "식품 유형 (또는 품목)": "사진에서 읽은 값",
        "품목보고번호 (또는 인증번호)": "사진에서 읽은 값",
        "내용량 / 구성": "사진에서 읽은 값 (2세트면 ×2 총량 포함)",
        "원재료명 및 함량 (또는 소재/재질)": "사진 원문 그대로",
        "영양정보": "사진 원문 그대로 (비식품이면 생략 가능)",
        "알레르기 유발물질": "사진 원문 그대로 (비식품이면 생략 가능)",
        "동일 제조시설 주의": "있을 경우 원문 그대로",
        "소비기한 (사진 기준)": "사진에 보일 경우 기재",
        "보관방법": "사진 원문 그대로",
        "포장재질": "있을 경우 기재",
        "업소명 및 소재지 (또는 제조자/수입자)": "사진 원문 그대로",
        "반품·교환 / 고객센터": "사진 원문 그대로",
        "기타 주의·신고 안내": "캔 뚜껑 주의, 국번없이 1399 등"
      }
    }
  ]"""
    else:
        image_block = ""
        gosi_schema = """  "bundle_summary": "사진 미첨부 (시트 기준 초안)",
  "gosi_items": []"""

    prompt = f"""
너는 한국 스마트스토어 위탁판매 상품 카피 초안 보조자다.
아래 상품 정보(및 첨부 사진이 있을 경우 사진 속 내용)로 카테고리와 세트 구성을 판단하고,
① 5종 인포그래픽 편집용 문구(③번 후기형 제외),
② 네이버 스마트에디터 ONE 상세페이지 참고 포인트,
③ 상품정보제공고시 추출 내용(`gosi_items`)을 순수 JSON 객체로 작성해라.

[상품 정보 (내부 원가·공급사 코드는 절대 언급하지 마)]
- 상품명: {p_name}
- 판매가: {int(s_price):,}원
- 기본 배송비(참고): {int(ship_cost):,}원
- 원산지(시트 추출): {origin_str}
- 용량·구성(시트 추출): {vol_str}
- 소비기한/유통기한(시트 추출): {shelf_str}
- 출고 마감(시트 추출): {cutoff_str}
- 판매준수가(있을 경우 이하 할인 금지): {min_price_str}
- 정제된 참고 메모: {safe_memo or "없음"}

{bundle_instruction}{image_block}
[절대 준수 규칙]
1. 시트와 사진 어디에도 없는 스펙(인증번호, HACCP, 유기농, 등급, 원재료 함량, 정확한 사이즈 등)은 지어내지 말고 "[도매처 상세 확인]"으로 남겨라.
2. 아래 금지어는 홍보 필드(`p_sub`, `badge_text`, `feat*`, `spec*`, `comp*`, `q*`, `a*`, `promo_*`, `coupon_text`, `stock_limit`, `naver_points`)에 쓰지 마라: {banned_str}
3. 일반식품이라면 효능·건강기능성·질병 예방 표현을 빼고 맛·향·요리 활용·보관 편의·선물 구성 위주로 작성해라.
4. "100%", "무조건", "최저가 보장" 같은 단정·과장 표현을 피하고 담백한 쇼핑몰 톤으로 모든 문장을 간결하게 작성해라.
5. 판매준수가가 있다면 준수가 미만 할인이나 과도한 쿠폰 문구를 쓰지 마라.
6. ship_info는 반드시 다음 중 하나만 선택해라: {ship_opts_json}
7. 반드시 아래 키를 모두 가진 순수 JSON 객체 하나만 반환해라 (마크다운 설명 금지):

{{
  "category": "판별한 카테고리명",
  "p_sub": "한 줄 서브 카피 (35자 이내)",
  "badge_text": "이모지 1개 + 상단 배지 (14자 이내)",
  "ship_info": "무료배송 또는 당일발송 등",
  "feat1": "핵심 포인트 1 (40자 이내)",
  "feat2": "핵심 포인트 2 (40자 이내)",
  "feat3": "핵심 포인트 3 (40자 이내)",
  "spec_label1": "스펙 항목 1 (12자 이내)",
  "spec_val1": "스펙 내용 1 (35자 이내)",
  "spec_label2": "스펙 항목 2 (12자 이내)",
  "spec_val2": "스펙 내용 2 (35자 이내)",
  "comp_criteria1": "비교 기준 1 (10자 이내)",
  "comp_bad1": "타사 일반 단점 1 (25자 이내)",
  "comp_good1": "이 상품 장점 1 (25자 이내)",
  "comp_criteria2": "비교 기준 2 (10자 이내)",
  "comp_bad2": "타사 일반 단점 2 (25자 이내)",
  "comp_good2": "이 상품 장점 2 (25자 이내)",
  "comp_criteria3": "비교 기준 3 (10자 이내)",
  "comp_bad3": "타사 일반 단점 3 (25자 이내)",
  "comp_good3": "이 상품 장점 3 (25자 이내)",
  "q1_text": "질문 1",
  "a1_text": "답변 1 (간결하게)",
  "q2_text": "질문 2",
  "a2_text": "답변 2 (간결하게)",
  "q3_text": "질문 3",
  "a3_text": "답변 3 (간결하게)",
  "promo_headline": "특가·구성 배너 타이틀 (22자 이내)",
  "coupon_text": "추가 혜택/준수가 유의 안내 (40자 이내)",
  "stock_limit": "재고/마감 참고 안내 (35자 이내)",
  "naver_points": [
    "네이버 스마트에디터 ONE 상세페이지 포인트 1",
    "포인트 2",
    "포인트 3",
    "포인트 4 (필수 표기사항 체크 등)"
  ],
  "caution_notes": [
    "도매처 상세에서 꼭 확인할 사항 1",
    "확인 사항 2"
  ],
{gosi_schema}
}}
""".strip()

    content_parts = [{"text": prompt}]
    for ip in (image_parts or []):
        content_parts.append({
            "inlineData": {
                "mimeType": ip["mime_type"],
                "data": ip["data_b64"],
            }
        })

    try:
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"
        resp = requests.post(
            endpoint,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={
                "contents": [{"parts": content_parts}],
                "generationConfig": {
                    "temperature": 0.35,
                    "responseMimeType": "application/json",
                },
            },
            timeout=(10, int(read_timeout)),
        )
        if resp.status_code != 200:
            err_detail = ""
            try:
                err_detail = resp.json().get("error", {}).get("message", "")
            except Exception:
                err_detail = resp.text[:160]
            if resp.status_code == 429:
                return None, [], "호출 한도(429) 초과", 429
            if resp.status_code == 404:
                return None, [], f"모델 사용 불가(404): {err_detail}", 404
            if resp.status_code == 503:
                return None, [], "서버 일시 혼잡(503)", 503
            if resp.status_code in (401, 403):
                return None, [], f"API 키/권한 오류(HTTP {resp.status_code}): {err_detail}", resp.status_code
            return None, [], f"Gemini API 오류 (HTTP {resp.status_code}): {err_detail}", resp.status_code

        data = resp.json()
        candidates = data.get("candidates", [])
        if not candidates:
            return None, [], "AI 응답이 비어 있습니다(안전 필터 차단 등).", 0

        finish_reason = candidates[0].get("finishReason", "")
        parts = candidates[0].get("content", {}).get("parts", [])
        raw_text = "".join([p.get("text", "") for p in parts]).strip()
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE).strip()

        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            m_obj = re.search(r"\{[\s\S]*\}", raw_text)
            if not m_obj:
                if finish_reason == "MAX_TOKENS":
                    return None, [], "길이 제한(MAX_TOKENS)으로 응답이 잘렸습니다.", 0
                return None, [], "JSON 형식 파싱 실패", 0
            parsed = json.loads(m_obj.group(0))

        if not isinstance(parsed, dict):
            return None, [], "AI 응답 구조 오류", 0

        base = build_rule_draft(p_name, memo_str, s_price, ship_cost, bundle_mode=bundle_mode)
        text_keys = [
            "category", "p_sub", "badge_text", "ship_info",
            "feat1", "feat2", "feat3", "spec_label1", "spec_val1", "spec_label2", "spec_val2",
            "comp_criteria1", "comp_bad1", "comp_good1",
            "comp_criteria2", "comp_bad2", "comp_good2",
            "comp_criteria3", "comp_bad3", "comp_good3",
            "q1_text", "a1_text", "q2_text", "a2_text", "q3_text", "a3_text",
            "promo_headline", "coupon_text", "stock_limit",
        ]
        for k in text_keys:
            if parsed.get(k):
                base[k] = _clean_text(parsed[k], max_len=160)

        if base["ship_info"] not in SHIP_OPTIONS:
            base["ship_info"] = "당일발송" if facts["cutoff"] else "무료배송"

        if isinstance(parsed.get("naver_points"), list) and parsed["naver_points"]:
            base["naver_points"] = [_clean_text(x, 180) for x in parsed["naver_points"][:6] if _clean_text(x)]

        bundle_summary, gosi_items, gosi_text = _format_gosi_output(parsed, eff_mode, p_name)
        if len(gosi_items) >= 2:
            eff_mode = "combo"
        base["bundle_mode"] = eff_mode
        base["bundle_summary"] = bundle_summary
        base["gosi_items"] = gosi_items
        base["gosi_text"] = gosi_text
        base["img_count"] = len(image_parts or [])

        rule_cautions = list(base["caution_notes"])
        if isinstance(parsed.get("caution_notes"), list) and parsed["caution_notes"]:
            merged_cautions = [_clean_text(x, 180) for x in parsed["caution_notes"][:5] if _clean_text(x)]
            for c_rule in rule_cautions:
                if c_rule not in merged_cautions:
                    merged_cautions.append(c_rule)
            base["caution_notes"] = merged_cautions
        base["caution_notes"] = _append_bundle_cautions(base["caution_notes"], eff_mode)

        if image_parts:
            c1 = "사진 추출 값(품목보고번호·함량·원산지·영양정보)은 화질에 따라 오타가 있을 수 있으니 원본 상세표·실물 라벨과 한 번 더 대조하세요."
            if c1 not in base["caution_notes"]:
                base["caution_notes"].insert(0, c1)
            has_shelf_key = any(
                "소비기한" in k or "유통기한" in k
                for it in gosi_items
                for k in it.get("fields", {}).keys()
            )
            if has_shelf_key:
                c2 = "사진의 소비기한은 촬영분 기준이므로 실제 입고·출고 물량에 따라 달라질 수 있습니다."
                if c2 not in base["caution_notes"]:
                    base["caution_notes"].insert(1, c2)

        # 후기형(③)은 허위 리뷰 방지를 위해 항상 플레이스홀더 유지
        base.update(REVIEW_PLACEHOLDERS)
        base["source"] = f"gemini:{model_id}"

        # 생성 결과 금지어 재검수 (홍보 문구·참고 포인트 대상, gosi_items 사실 표기 제외)
        flagged = []
        promo_keys = [k for k in text_keys if k != "category"]
        all_joined = " ".join([str(base.get(k, "")) for k in promo_keys] + base.get("naver_points", []))
        if legal_risk_dict:
            for bw, (reason, alt) in legal_risk_dict.items():
                if bw in all_joined:
                    flagged.append(f"`{bw}` ({reason} → `{alt}`)")
        if eff_mode == "double" and "1+1" in all_joined:
            flagged.append("`1+1` (무료증정 오인 소지 → `2세트 구성` / `총 OO개 실속 세트`)")

        return base, flagged, "", 200
    except requests.exceptions.ReadTimeout:
        return None, [], f"응답 시간 초과 ({int(read_timeout)}초)", 408
    except requests.exceptions.ConnectTimeout:
        return None, [], "연결 시간 초과 (10초)", 408
    except requests.exceptions.ConnectionError as e:
        return None, [], f"네트워크 연결 오류 ({type(e).__name__})", 0
    except Exception as e:
        return None, [], f"호출 오류: {type(e).__name__} ({e})", 0


def render_ai_copy_bar(prod_sig, p_name, memo_str, s_price, ship_cost, legal_risk_dict):
    drafts = st.session_state.setdefault("mk1_drafts", {})
    vers = st.session_state.setdefault("mk1_vers", {})
    flagged_map = st.session_state.setdefault("mk1_flagged", {})
    dead_models = st.session_state.setdefault("mk1_dead_models", set())

    auto_bundle_mode = detect_bundle_mode(p_name, memo_str)
    if prod_sig not in drafts:
        drafts[prod_sig] = build_rule_draft(p_name, memo_str, s_price, ship_cost, bundle_mode=auto_bundle_mode)
        vers[prod_sig] = 0

    cur_draft = drafts[prod_sig]
    sig_hash = hashlib.md5(prod_sig.encode()).hexdigest()[:8]

    if "mk1_flash" in st.session_state:
        lvl, msg = st.session_state.pop("mk1_flash")
        if lvl == "success":
            st.success(msg)
        elif lvl == "error":
            st.error(msg)
        else:
            st.warning(msg)

    secret_key = _get_secret("GEMINI_API_KEY")
    secret_model = _get_secret("GEMINI_MODEL")

    with st.container(border=True):
        top_l, top_r = st.columns([1.4, 1.0])
        with top_l:
            raw_src = str(cur_draft.get("source", "rule"))
            if raw_src == "rule":
                src_label = "⚡ 앱 자체 카테고리 자동 초안"
            else:
                clean_m = raw_src.replace("gemini:", "")
                img_n = int(cur_draft.get("img_count", 0))
                g_cnt = len(cur_draft.get("gosi_items") or [])
                tags = []
                if img_n > 0:
                    tags.append(f"사진 {img_n}장")
                if g_cnt >= 2:
                    tags.append(f"구성 {g_cnt}종 분리")
                elif cur_draft.get("bundle_mode") == "double":
                    tags.append("2세트")
                extra_tag = f" · {' / '.join(tags)}" if tags else ""
                src_label = f"✨ Gemini AI 초안 ({clean_m}{extra_tag})"
            st.markdown(f"**🤖 자동 문구 도우미** · 감지 카테고리: **`{cur_draft.get('category', '일반')}`** · 상태: `{src_label}`")

        selected_bundle_label = st.selectbox(
            "🎁 세트·조합 상품 유형 (고시 분리 방식)",
            BUNDLE_OPTIONS,
            index=BUNDLE_CODE_TO_IDX.get(auto_bundle_mode, 0),
            key=f"mk1_bmode_{sig_hash}",
            help="서로 다른 제품 조합 세트(예: 올리브유+런천미트)는 각 제품 정보표 사진을 따로 올려 함께 실행하면 [구성 1]/[구성 2]로 분리 출력됩니다.",
        )
        selected_bundle_mode = BUNDLE_CODE_MAP[selected_bundle_label]
        if selected_bundle_mode != "auto" and cur_draft.get("bundle_mode") and cur_draft.get("bundle_mode") != selected_bundle_mode:
            st.caption("ℹ️ 세트 유형을 변경하셨습니다. 아래 생성 또는 초기화 버튼을 누르면 새 유형으로 반영됩니다.")

        uploaded_imgs = st.file_uploader(
            "📸 [선택] 상품 · 상세정보표 사진 업로드 (최대 4장 · JPG/PNG/WebP)",
            type=["jpg", "jpeg", "png", "webp"],
            accept_multiple_files=True,
            key=f"mk1_imgs_{sig_hash}",
            help="조합 세트는 A제품 정보표 사진 + B제품 정보표 사진을 함께 올리세요. 대표 사진과 정보표를 나눠 올리면 작은 글씨 인식 정확도가 올라갑니다.",
        )
        if uploaded_imgs:
            preview_files = uploaded_imgs[:4]
            p_cols = st.columns(len(preview_files))
            for idx_p, pf in enumerate(preview_files):
                with p_cols[idx_p]:
                    try:
                        st.image(pf.getvalue(), caption=f"{pf.name[:16]}", width=110)
                    except Exception:
                        st.caption(f"🖼️ {pf.name}")
            if len(uploaded_imgs) > 4:
                st.caption("⚠️ 5장 이상 선택하셨습니다. 앞쪽 4장만 함께 분석합니다.")
        else:
            if selected_bundle_mode == "combo":
                st.caption("💡 조합 세트입니다! **제품 A 정보표 + 제품 B 정보표**를 같이 올리면 `[구성 1]` / `[구성 2]`로 분리해 추출합니다.")
            elif selected_bundle_mode == "double":
                st.caption("💡 동일 제품 2세트입니다! 단품 정보표 **1장**만 올려도 내용량·총 수량을 2배로 계산해 정리합니다.")
            else:
                st.caption("💡 사진 없이 눌러도 시트 정보로 초안을 생성하며, 상세표 사진을 올리면 원재료·영양성분·고시 항목까지 함께 추출합니다.")

        with top_r:
            btn_c1, btn_c2 = st.columns(2)
            with btn_c1:
                if uploaded_imgs:
                    n_show = min(len(uploaded_imgs), 4)
                    ai_btn_label = (
                        f"✨ 사진({n_show}장)+조합 분리 생성"
                        if selected_bundle_mode == "combo"
                        else f"✨ 사진({n_show}장)+초안 생성"
                    )
                else:
                    ai_btn_label = "✨ Gemini로 맞춤 초안 생성"
                run_ai_click = st.button(
                    ai_btn_label,
                    type="primary",
                    use_container_width=True,
                    key=f"btn_ai_{sig_hash}",
                )
            with btn_c2:
                reset_rule_click = st.button(
                    "↺ 시트 기준 초안 초기화",
                    use_container_width=True,
                    key=f"btn_rst_{sig_hash}",
                )

        if flagged_map.get(prod_sig):
            st.error("🚨 **홍보 초안 내 주의·금지어 감지 (직접 수정 권장):** " + ", ".join(flagged_map[prod_sig]))

        gosi_items = cur_draft.get("gosi_items") or []
        has_gosi = bool(cur_draft.get("gosi_text")) or bool(gosi_items)
        with st.expander("📋 추출된 상품정보제공고시 · 네이버 상세페이지 참고 포인트 (우측 상단 버튼으로 복사)", expanded=has_gosi):
            if has_gosi:
                st.markdown("**📑 사진에서 추출한 상품정보제공고시 / 라벨 정보 (네이버 등록 시 참고)**")
                if len(gosi_items) >= 2:
                    tab_labels = ["전체 통합 복사"] + [
                        f"{idx_g + 1}. {it.get('label', f'구성 {idx_g + 1}')[:16]}"
                        for idx_g, it in enumerate(gosi_items)
                    ]
                    g_tabs = st.tabs(tab_labels)
                    with g_tabs[0]:
                        st.code(cur_draft.get("gosi_text", ""), language=None)
                    for idx_g, it in enumerate(gosi_items):
                        with g_tabs[idx_g + 1]:
                            item_lines = "\n".join([f"• {k}: {v}" for k, v in it.get("fields", {}).items()])
                            st.code(f"=== {it.get('label', f'구성 {idx_g + 1}')} ===\n{item_lines}", language=None)
                else:
                    st.code(cur_draft.get("gosi_text", ""), language=None)
                st.caption("⚠️ 작은 글씨 오탈자·입고 로트별 소비기한 차이를 원본 상세표 및 실물 라벨과 한 번 더 대조하세요.")
                st.markdown("---")

            st.markdown("**📝 네이버 스마트에디터 ONE 상세페이지 작성 참고 포인트**")
            naver_pts = cur_draft.get("naver_points", [])
            naver_txt = "\n".join([f"- {pt}" for pt in naver_pts])
            st.code(f"[{cur_draft.get('category', '')}] {cur_draft.get('p_name', p_name)}\n\n{naver_txt}", language=None)
            if cur_draft.get("caution_notes"):
                st.caption("⚠️ 발행 전 체크: " + " / ".join(cur_draft["caution_notes"]))

        with st.expander("⚙️ Gemini API 설정 (키 · 모델 선택 · 빠른 연결 테스트)", expanded=not bool(secret_key)):
            if secret_key:
                st.caption("🔐 Streamlit Secrets에서 `GEMINI_API_KEY`가 감지되었습니다.")
                active_key = secret_key
            else:
                active_key = st.text_input(
                    "임시 Gemini API 키 입력 (저장되지 않음 · Secrets 등록 권장)",
                    type="password",
                    key="mk1_temp_gemini_key",
                    help="Streamlit Cloud → Manage app → Settings → Secrets에 GEMINI_API_KEY = \"...\"로 넣으면 매번 입력하지 않아도 됩니다.",
                )

            cfg_l, cfg_r = st.columns(2)
            with cfg_l:
                prefer_lite = st.checkbox(
                    "⚡ 빠른 Lite 모델 우선 선택 (3.x 계열 우선)",
                    value=True,
                    key="mk1_prefer_lite_v5",
                )
            with cfg_r:
                read_timeout = st.slider(
                    "⏱️ 모델당 최대 응답 대기시간 (초)",
                    min_value=15,
                    max_value=120,
                    value=50,
                    step=5,
                    key="mk1_read_timeout_v5",
                )

            model_key_hash = hashlib.md5(active_key.encode()).hexdigest()[:8] if active_key else ""
            cached_models = st.session_state.get("mk1_gemini_models_v5", {})
            raw_model_list = cached_models.get(model_key_hash, [])

            b_m1, b_m2 = st.columns(2)
            with b_m1:
                fetch_clicked = bool(active_key) and st.button("🔍 모델 목록 자동 조회", key="btn_fetch_models_v5", use_container_width=True)
            with b_m2:
                ping_clicked = bool(active_key) and st.button("⚡ 빠른 연결 테스트(최대 4개)", key="btn_ping_models_v5", use_container_width=True)

            if fetch_clicked:
                found_models, m_err = fetch_available_gemini_models(active_key, prefer_lite=prefer_lite)
                if m_err:
                    st.warning(m_err)
                else:
                    cached_models[model_key_hash] = found_models
                    st.session_state["mk1_gemini_models_v5"] = cached_models
                    raw_model_list = found_models
                    st.success(f"사용 가능한 후보 모델 {len(found_models)}개를 불러왔습니다.")

            alive_models = [m for m in raw_model_list if m not in dead_models]
            model_list = (
                sorted(list(dict.fromkeys(alive_models)), key=lambda m: _model_sort_key(m, prefer_lite=prefer_lite))
                if alive_models
                else []
            )

            if ping_clicked:
                if not model_list:
                    found_models, m_err = fetch_available_gemini_models(active_key, prefer_lite=prefer_lite)
                    if m_err or not found_models:
                        st.warning(m_err or "조회된 모델이 없습니다.")
                    else:
                        cached_models[model_key_hash] = found_models
                        st.session_state["mk1_gemini_models_v5"] = cached_models
                        raw_model_list = found_models
                        alive_models = [m for m in raw_model_list if m not in dead_models]
                        model_list = sorted(list(dict.fromkeys(alive_models)), key=lambda m: _model_sort_key(m, prefer_lite=prefer_lite))

                if model_list:
                    test_targets = _pick_fallback_models("", model_list, dead_models, prefer_lite=prefer_lite, max_tries=4)
                    ping_lines = []
                    fastest = (None, 9999.0)
                    with st.spinner("짧은 'OK' 요청으로 현재 살아있는 모델을 확인 중입니다..."):
                        for tm in test_targets:
                            ok, label, elapsed, code = ping_gemini_model(active_key, tm, timeout_sec=12)
                            if code == 404:
                                dead_models.add(tm)
                            ping_lines.append(f"- `{tm}`: {label}")
                            if ok and elapsed < fastest[1]:
                                fastest = (tm, elapsed)
                    st.session_state["mk1_ping_results"] = (model_key_hash, ping_lines, fastest[0])
                    st.rerun()

            if "mk1_ping_results" in st.session_state:
                p_hash, p_lines, p_fastest = st.session_state["mk1_ping_results"]
                if p_hash == model_key_hash:
                    st.markdown("\n".join(p_lines))
                    if p_fastest:
                        st.success(f"추천 모델: `{p_fastest}` (드롭다운에서 선택하거나 Secrets의 `GEMINI_MODEL`에 고정하세요)")
                    else:
                        st.warning("지금 응답하는 모델이 없습니다. 잠시 후 다시 테스트하세요.")

            if dead_models:
                st.caption("제외된 404/종료 모델: " + ", ".join(sorted(dead_models)))

            sel_key = f"mk1_model_sel_v5_{int(prefer_lite)}"
            if model_list:
                if sel_key in st.session_state and st.session_state[sel_key] not in model_list:
                    del st.session_state[sel_key]
                default_idx = model_list.index(secret_model) if (secret_model in model_list) else 0
                selected_model = st.selectbox(
                    "사용할 Gemini 모델 (404 모델 자동 제외됨)",
                    model_list,
                    index=default_idx,
                    key=sel_key,
                )
            else:
                selected_model = st.text_input(
                    "사용할 Gemini 모델 ID (비워두면 3.x Lite 우선 자동 탐색)",
                    value=secret_model if secret_model not in dead_models else "",
                    placeholder="비워두면 3.x Lite/Flash 순 자동 탐색",
                    key="mk1_model_txt_v5",
                ).strip()

    if reset_rule_click:
        drafts[prod_sig] = build_rule_draft(p_name, memo_str, s_price, ship_cost, bundle_mode=selected_bundle_mode)
        vers[prod_sig] = vers.get(prod_sig, 0) + 1
        flagged_map.pop(prod_sig, None)
        st.session_state["mk1_flash"] = ("success", "시트 정보 기준 자동 초안으로 초기화했습니다.")
        st.rerun()

    if run_ai_click:
        if not active_key:
            st.session_state["mk1_flash"] = ("warning", "Gemini API 키가 없습니다. 위 설정창에 임시 입력하거나 Streamlit Secrets에 GEMINI_API_KEY를 등록하세요.")
            st.rerun()

        image_parts, img_warnings = _prepare_image_parts(uploaded_imgs, max_count=4)
        target_name = cur_draft.get("p_name", p_name) or p_name
        status_box = st.empty()
        with st.spinner("Gemini가 상품 정보와 사진을 분석해 초안을 작성 중입니다..."):
            if not model_list:
                auto_models, auto_err = fetch_available_gemini_models(active_key, prefer_lite=prefer_lite)
                if auto_err or not auto_models:
                    status_box.empty()
                    st.session_state["mk1_flash"] = ("error", auto_err or "모델을 자동 선택하지 못했습니다.")
                    st.rerun()
                cached_models[model_key_hash] = auto_models
                st.session_state["mk1_gemini_models_v5"] = cached_models
                model_list = [m for m in auto_models if m not in dead_models]

            try_models = _pick_fallback_models(selected_model, model_list, dead_models, prefer_lite=prefer_lite, max_tries=5)

            if not try_models:
                status_box.empty()
                st.session_state["mk1_flash"] = ("error", "시도 가능한 모델이 남아 있지 않습니다. 새로고침 후 모델 목록을 다시 조회하세요.")
                st.rerun()

            img_status_txt = f" · 사진 {len(image_parts)}장 포함" if image_parts else ""
            ai_draft, flagged, err_msg, used_model = None, [], "", ""
            tried_notes = []
            for idx_m, cand_model in enumerate(try_models):
                max_local_tries = 2 if (idx_m == 0 and "lite" in cand_model.lower()) else 1
                for local_try in range(max_local_tries):
                    retry_txt = " (혼잡 재시도)" if local_try > 0 else ""
                    status_box.info(
                        f"⏳ [{idx_m + 1}/{len(try_models)}] `{cand_model}`{retry_txt} 호출 중{img_status_txt}... (최대 {read_timeout}초 대기)"
                    )
                    ai_draft, flagged, err_msg, status_code = generate_copy_with_gemini(
                        active_key,
                        cand_model,
                        target_name,
                        memo_str,
                        s_price,
                        ship_cost,
                        legal_risk_dict,
                        read_timeout=read_timeout,
                        image_parts=image_parts,
                        bundle_mode=selected_bundle_mode,
                    )
                    if not err_msg:
                        used_model = cand_model
                        break
                    if status_code == 404:
                        dead_models.add(cand_model)
                        tried_notes.append(f"- `{cand_model}`: 사용 불가(404) — 자동 제외됨")
                        break
                    if status_code in (401, 403):
                        tried_notes.append(f"- `{cand_model}`: {err_msg}")
                        break
                    if status_code == 503 and local_try + 1 < max_local_tries:
                        time.sleep(2)
                        continue
                    tried_notes.append(f"- `{cand_model}`: {err_msg}")
                    break

                if used_model:
                    break
                if status_code in (401, 403):
                    break

            status_box.empty()

        warn_suffix = ("\n\n⚠️ 파일 안내: " + " / ".join(img_warnings)) if img_warnings else ""
        if err_msg and not used_model:
            details = "\n".join(tried_notes) if tried_notes else f"- {err_msg}"
            st.session_state["mk1_flash"] = (
                "error",
                "모든 후보 모델 호출에 실패했습니다.\n"
                + details
                + warn_suffix
                + "\n\n💡 사진이 많거나 서버 혼잡(503)이 겹치면 대기시간을 60~90초로 늘리거나 정보표 영역만 캡처해 다시 시도하세요.",
            )
        else:
            drafts[prod_sig] = ai_draft
            vers[prod_sig] = vers.get(prod_sig, 0) + 1
            if flagged:
                flagged_map[prod_sig] = flagged
            else:
                flagged_map.pop(prod_sig, None)
            fallback_note = f" (혼잡·오류로 `{used_model}`로 자동 전환)" if selected_model and used_model != selected_model else ""
            g_cnt = len(ai_draft.get("gosi_items") or [])
            if image_parts and g_cnt >= 2:
                photo_note = f" 사진 {len(image_parts)}장을 분석해 `[구성 1]`~`[구성 {g_cnt}]` 고시 정보를 아래 탭별로 분리했습니다."
            elif image_parts:
                photo_note = f" 사진 {len(image_parts)}장 분석 내용(고시·라벨)이 아래 복사용 박스에 정리되었습니다."
            else:
                photo_note = ""
            st.session_state["mk1_flash"] = (
                "success",
                f"✨ Gemini({used_model})가 [{ai_draft.get('category', '')}] 기준으로 초안을 채웠습니다.{photo_note}{fallback_note}{warn_suffix}",
            )
        st.rerun()

    return drafts[prod_sig], vers[prod_sig]


def render_edit_fields(prod_sig, draft, ver, template_type, default_s_price, default_s_url):
    sig_hash = hashlib.md5(prod_sig.encode()).hexdigest()[:8]

    def _wk(name):
        return f"mk1_{sig_hash}_v{ver}_{name}"

    def _t(label, field, fallback=""):
        val = st.text_input(label, value=str(draft.get(field, fallback)), key=_wk(field))
        draft[field] = val
        return val

    st.markdown("#### ✏️ 공통 기본 정보 & 컬러 테마 설정")
    p_name = _t("📦 상품 메인 제목", "p_name")
    p_sub = _t("💬 한 줄 서브 카피", "p_sub")

    cp1, cp2, cp3 = st.columns(3)
    with cp1:
        def_orig = int(default_s_price * 1.35 // 100 * 100) if default_s_price > 0 else 0
        orig_price = st.number_input("정상가 (할인 전)", value=def_orig, step=1000, min_value=0, key=_wk("orig_price"))
    with cp2:
        s_price = st.number_input("스마트스토어 판매가", value=max(0, int(default_s_price)), step=500, min_value=0, key=_wk("s_price"))
    with cp3:
        cur_ship = draft.get("ship_info", "무료배송")
        ship_idx = SHIP_OPTIONS.index(cur_ship) if cur_ship in SHIP_OPTIONS else 0
        ship_info = st.selectbox("🚚 혜택 강조 태그", SHIP_OPTIONS, index=ship_idx, key=_wk("ship_info"))
        draft["ship_info"] = ship_info

    disc_rate = int((1 - (s_price / orig_price)) * 100) if orig_price > s_price and orig_price > 0 else 0

    cs1, cs2 = st.columns(2)
    with cs1:
        badge_text = _t("🏅 상단 강조 뱃지", "badge_text", "🔥 스마트스토어 추천")
        rating_stars = st.select_slider("⭐ 별점 표시", options=RATING_OPTIONS, value="⭐⭐⭐⭐⭐", key=_wk("rating"))
    with cs2:
        theme_choice = st.selectbox("🎨 카드 컬러 테마", THEME_OPTIONS, key=_wk("theme"))
        s_url = st.text_input("🏪 스마트스토어 구매 링크", value=default_s_url, key=_wk("s_url"))

    img_url = st.text_input("🖼️ 상품 이미지 URL (선택사항)", value="", placeholder="https://...", key=_wk("img_url"))

    st.markdown("#### 📝 선택한 템플릿 전용 상세 문구 편집 (참고 후 직접 수정)")
    if "③" in template_type:
        st.warning("⚠️ 가짜 리뷰 게시 방지를 위해 ③번(후기형)은 자동 생성하지 않습니다. 실제 구매자 후기가 쌓인 뒤 직접 옮겨 적으세요.")

    if "①" in template_type:
        _t("✔️ 핵심 포인트 1", "feat1")
        _t("✔️ 핵심 포인트 2", "feat2")
        _t("✔️ 핵심 포인트 3", "feat3")
        sp1, sp2 = st.columns(2)
        with sp1:
            _t("스펙 항목 1", "spec_label1")
            _t("스펙 내용 1", "spec_val1")
        with sp2:
            _t("스펙 항목 2", "spec_label2")
            _t("스펙 내용 2", "spec_val2")
    elif "②" in template_type:
        _t("비교 기준 1", "comp_criteria1")
        _t("타사 일반 제품 1", "comp_bad1")
        _t("우리 스토어 상품 1", "comp_good1")
        _t("비교 기준 2", "comp_criteria2")
        _t("타사 일반 제품 2", "comp_bad2")
        _t("우리 스토어 상품 2", "comp_good2")
        _t("비교 기준 3", "comp_criteria3")
        _t("타사 일반 제품 3", "comp_bad3")
        _t("우리 스토어 상품 3", "comp_good3")
    elif "③" in template_type:
        _t("리뷰어 1 정보", "rev1_user")
        _t("베스트 후기 1", "rev1_text")
        _t("리뷰어 2 정보", "rev2_user")
        _t("베스트 후기 2", "rev2_text")
        _t("리뷰어 3 정보", "rev3_user")
        _t("베스트 후기 3", "rev3_text")
    elif "④" in template_type:
        _t("질문 Q1", "q1_text")
        _t("답변 A1", "a1_text")
        _t("질문 Q2", "q2_text")
        _t("답변 A2", "a2_text")
        _t("질문 Q3", "q3_text")
        _t("답변 A3", "a3_text")
    elif "⑤" in template_type:
        _t("🔥 특가 메인 타이틀", "promo_headline")
        _t("🎟️ 추가 혜택 문구", "coupon_text")
        _t("⏳ 잔여 수량 / 마감 안내", "stock_limit")

    return {
        "p_name": p_name,
        "p_sub": p_sub,
        "orig_price": orig_price,
        "s_price": s_price,
        "ship_info": ship_info,
        "disc_rate": disc_rate,
        "badge_text": badge_text,
        "rating_stars": rating_stars,
        "theme_choice": theme_choice,
        "s_url": s_url,
        "img_url": img_url,
        "feat1": draft.get("feat1", ""),
        "feat2": draft.get("feat2", ""),
        "feat3": draft.get("feat3", ""),
        "spec_label1": draft.get("spec_label1", ""),
        "spec_val1": draft.get("spec_val1", ""),
        "spec_label2": draft.get("spec_label2", ""),
        "spec_val2": draft.get("spec_val2", ""),
        "comp_criteria1": draft.get("comp_criteria1", ""),
        "comp_bad1": draft.get("comp_bad1", ""),
        "comp_good1": draft.get("comp_good1", ""),
        "comp_criteria2": draft.get("comp_criteria2", ""),
        "comp_bad2": draft.get("comp_bad2", ""),
        "comp_good2": draft.get("comp_good2", ""),
        "comp_criteria3": draft.get("comp_criteria3", ""),
        "comp_bad3": draft.get("comp_bad3", ""),
        "comp_good3": draft.get("comp_good3", ""),
        "rev1_user": draft.get("rev1_user", ""),
        "rev1_text": draft.get("rev1_text", ""),
        "rev2_user": draft.get("rev2_user", ""),
        "rev2_text": draft.get("rev2_text", ""),
        "rev3_user": draft.get("rev3_user", ""),
        "rev3_text": draft.get("rev3_text", ""),
        "q1_text": draft.get("q1_text", ""),
        "a1_text": draft.get("a1_text", ""),
        "q2_text": draft.get("q2_text", ""),
        "a2_text": draft.get("a2_text", ""),
        "q3_text": draft.get("q3_text", ""),
        "a3_text": draft.get("a3_text", ""),
        "promo_headline": draft.get("promo_headline", ""),
        "coupon_text": draft.get("coupon_text", ""),
        "stock_limit": draft.get("stock_limit", ""),
    }
