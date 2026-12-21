import hashlib
import re
import streamlit as st


def _rk(sig_hash, name):
    return f"reg_{sig_hash}_{name}"


def _clean_line(val):
    return re.sub(r"\s+", " ", str(val or "")).strip()


def _find_gosi_val(fields, keywords):
    if not isinstance(fields, dict):
        return ""
    for k, v in fields.items():
        if any(kw in str(k) for kw in keywords):
            txt = _clean_line(v)
            if txt:
                return txt
    return ""


def _split_producer_addr(raw_txt):
    s = _clean_line(raw_txt)
    if not s:
        return "", ""
    if "/" in s:
        left, right = s.split("/", 1)
        return left.strip(), right.strip()
    return s, "라벨·도매처 상세의 소재지 확인 후 입력 (수입품은 생산자·수입자·제조국 포함)"


def _build_processed_food_fields(
    g_name,
    g_bundle,
    g_facts,
    gosi_items,
    cs_phone,
    is_imported_hint=False,
):
    """가공식품 상품정보제공고시 실제 화면(14개 항목) 순서대로 복사용 값을 조립합니다."""
    facts = g_facts or {}
    vol_hint = facts.get("volume") or "도매처 라벨의 단품 용량·수량 확인 입력"
    shelf_hint = facts.get("shelf_life") or "수시 입고 상품으로 도매처 최신 출고분 기준 (제품 별도 표기)"

    if gosi_items:
        is_multi = len(gosi_items) >= 2
        prod_names, food_types, producers, addrs = [], [], [], []
        vol_lines, qty_lines, ingredients, nutritions, cautions = [], [], [], [], []
        shelf_photos = []
        import_detected = is_imported_hint

        for idx, item in enumerate(gosi_items):
            lbl = _clean_line(item.get("label") or f"[구성 {idx + 1}]")
            prefix = f"{lbl} " if is_multi else ""
            flds = item.get("fields", {}) or {}

            v_name = _find_gosi_val(flds, ["제품명", "브랜드"]) or "[도매처 라벨 확인]"
            v_type = _find_gosi_val(flds, ["식품 유형", "식품유형", "품목"]) or "[도매처 라벨 확인]"
            v_rpt = _find_gosi_val(flds, ["품목보고번호"])
            v_vol = _find_gosi_val(flds, ["내용량", "용량", "구성"]) or vol_hint
            v_ing = _find_gosi_val(flds, ["원재료"]) or "[라벨 원문 그대로 입력]"
            v_nut = _find_gosi_val(flds, ["영양"]) or "[라벨 영양정보 직접입력 또는 해당사항 없음 확인]"
            v_allergy = _find_gosi_val(flds, ["알레르기"])
            v_facility = _find_gosi_val(flds, ["동일 제조시설", "혼입"])
            v_shelf = _find_gosi_val(flds, ["소비기한", "유통기한"])
            v_storage = _find_gosi_val(flds, ["보관"])
            v_pack = _find_gosi_val(flds, ["포장재질"])
            v_maker_raw = _find_gosi_val(flds, ["업소명", "소재지", "제조자", "수입자"])
            v_etc = _find_gosi_val(flds, ["주의", "신고"])

            if any(tk in f"{v_maker_raw} {v_ing}" for tk in ["수입원", "수입자", "수입업소", "스페인산", "이탈리아산", "멕시코산", "페루산"]):
                import_detected = True

            maker, addr = _split_producer_addr(v_maker_raw)
            prod_names.append(f"{prefix}{v_name}")
            if v_rpt and v_rpt != "확인 필요":
                food_types.append(f"{prefix}{v_type} (품목보고번호: {v_rpt})")
            else:
                food_types.append(f"{prefix}{v_type}")
            producers.append(f"{prefix}{maker or '[라벨 업소명 확인]'}")
            addrs.append(f"{prefix}{addr or '[라벨 소재지 확인]'}")

            if g_bundle == "double" and not is_multi:
                vol_lines.append(f"{v_vol} (2세트 구성 시 총 수량·중량 ×2 확인 입력)")
                qty_lines.append("2세트 (라벨 입수 × 2 확인 입력)")
            else:
                vol_lines.append(f"{prefix}{v_vol}")
                qty_lines.append(f"{prefix}1세트 (라벨 기준 실제 입수 확인 입력)")

            ingredients.append(f"{prefix}{v_ing}")
            nutritions.append(f"{prefix}{v_nut}")

            c_parts = []
            if v_allergy:
                c_parts.append(f"알레르기 유발물질: {v_allergy}")
            if v_facility:
                c_parts.append(f"동일 제조시설 주의: {v_facility}")
            if v_storage:
                c_parts.append(f"보관방법: {v_storage}")
            if v_pack:
                c_parts.append(f"포장재질: {v_pack}")
            if v_etc:
                c_parts.append(v_etc)
            c_joined = " / ".join(c_parts)
            if "1399" not in c_joined:
                c_joined = (c_joined + " / " if c_joined else "") + "부정·불량식품 신고는 국번없이 1399"
            cautions.append(f"{prefix}{c_joined}")

            if v_shelf:
                shelf_photos.append(f"{prefix}{v_shelf}")

        shelf_note = " / ".join(shelf_photos)
        shelf_input = (
            f"수시 입고 상품으로 도매처 최신 출고분 기준 (사진 참고: {shelf_note} / 실물 라벨 확인)"
            if shelf_note
            else shelf_hint
        )
        return {
            "has_photo": True,
            "import_detected": import_detected,
            "제품명": "\n".join(prod_names),
            "식품의 유형": "\n".join(food_types),
            "생산자": "\n".join(producers),
            "소재지": "\n".join(addrs),
            "제조연월일": "수시 입고 상품으로 제조일자 별도 표기 (도매처 최신 출고분 기준)",
            "소비기한 또는 품질유지기한": shelf_input,
            "포장단위별 내용물의 용량(중량), 수량": "\n".join(vol_lines),
            "포장단위별 수량": "\n".join(qty_lines),
            "원재료명 및 함량": "\n".join(ingredients),
            "영양성분": "\n".join(nutritions),
            "소비자안전을 위한 주의사항": "\n".join(cautions),
            "소비자 상담 관련 전화번호": cs_phone,
        }

    # 사진 추출 결과가 아직 없을 때 기본 템플릿
    if g_bundle == "combo":
        return {
            "has_photo": False,
            "import_detected": is_imported_hint,
            "제품명": "[구성 1] 제품명 / [구성 2] 제품명 (4번 메뉴 1번 탭에 각 라벨 사진 업로드 권장)",
            "식품의 유형": "[구성 1] 예: 압착올리브유 / [구성 2] 예: 프레스햄(식육통조림/멸균제품)",
            "생산자": "[구성 1] 라벨 업소명 / [구성 2] 라벨 업소명",
            "소재지": "[구성 1] 소재지(수입품은 수입자·제조국 포함) / [구성 2] 소재지",
            "제조연월일": "수시 입고 상품으로 제조일자 별도 표기 (구성품별 상이)",
            "소비기한 또는 품질유지기한": shelf_hint,
            "포장단위별 내용물의 용량(중량), 수량": "[구성 1] 용량×수량 / [구성 2] 용량×수량",
            "포장단위별 수량": "[구성 1] 1세트 / [구성 2] 1세트 (총 2종 조합)",
            "원재료명 및 함량": "[구성 1] 라벨 원문 그대로 입력\n[구성 2] 라벨 원문 그대로 입력",
            "영양성분": "[구성 1] 라벨 영양정보 직접입력\n[구성 2] 라벨 영양정보 직접입력",
            "소비자안전을 위한 주의사항": (
                "[구성 1] 알레르기·보관법·파손 주의 입력\n"
                "[구성 2] 알레르기·보관법·개봉 주의 입력\n"
                "공통: 부정·불량식품 신고는 국번없이 1399"
            ),
            "소비자 상담 관련 전화번호": cs_phone,
        }

    qty_def = "2세트 (단품 입수 × 2 확인 입력)" if g_bundle == "double" else "1세트 (라벨 기준 입수 확인 입력)"
    vol_def = f"{vol_hint} × 2세트" if g_bundle == "double" else vol_hint
    return {
        "has_photo": False,
        "import_detected": is_imported_hint,
        "제품명": f"{g_name} (실제 라벨 제품명 확인 입력)",
        "식품의 유형": "도매처 라벨의 식품의 유형 확인 입력 (예: 프레스햄 / 압착올리브유)",
        "생산자": "도매처 라벨의 업소명/제조사 확인 입력",
        "소재지": "도매처 라벨의 소재지 확인 입력 (수입품은 생산자, 수입자 및 제조국 표기)",
        "제조연월일": "수시 입고 상품으로 제조일자 별도 표기 (도매처 최신 출고분 기준)",
        "소비기한 또는 품질유지기한": shelf_hint,
        "포장단위별 내용물의 용량(중량), 수량": vol_def,
        "포장단위별 수량": qty_def,
        "원재료명 및 함량": "도매처 라벨의 원재료명·원산지·함량 원문 그대로 입력",
        "영양성분": "표시대상 식품이면 직접입력 (비대상만 '해당사항 없음' 선택)",
        "소비자안전을 위한 주의사항": (
            "알레르기 유발물질·동일 제조시설 주의·보관방법·개봉 시 주의사항 입력 / "
            "부정·불량식품 신고는 국번없이 1399"
        ),
        "소비자 상담 관련 전화번호": cs_phone,
    }


def _default_gosi_group(g_cat, g_name):
    low = f"{g_cat} {g_name}".lower()
    if "식품" in g_cat:
        return "가공식품"
    if "캠핑" in g_cat or "레저" in g_cat:
        return "스포츠용품"
    if "소형가전" in g_cat or "디지털" in g_cat:
        return "소형전자 / 디지털 / 계절가전"
    if any(k in low for k in ["텀블러", "식기", "냄비", "주방", "머그", "도시락"]):
        return "주방용품"
    if any(k in low for k in ["테이블", "의자", "선반", "수납장", "가구"]):
        return "가구 (침대/소파/싱크대/DIY제품)"
    return "기타 재화"


def _suggest_category_search_kw(g_cat, g_name):
    low = f"{g_cat} {g_name}".lower()
    if "올리브" in low:
        return "올리브유 (또는 식용유/올리브오일 선물세트)"
    if "아보카도" in low or "아보" in low:
        return "아보카도오일 (또는 식용유/오일 선물세트)"
    if "런천미트" in low:
        return "런천미트 (또는 햄/통조림 선물세트)"
    if "캠핑" in low and "테이블" in low:
        return "캠핑테이블"
    if "손난로" in low:
        return "충전식 손난로"
    if "가습기" in low:
        return "가습기"
    if "청소기" in low:
        return "차량용 청소기 (또는 미니 청소기)"
    if "식품" in g_cat:
        return "가공식품 / 식품 선물세트 (주력 구성품 기준 최종 카테고리 선택)"
    return re.sub(r"\[.*?\]|\(.*?\)", "", str(g_name or "")).strip()[:20] or "상품 핵심 키워드"


def render_smartstore_guide(
    g_sig,
    g_name,
    g_short_name,
    g_vendor,
    g_w_price,
    g_s_price,
    g_ship,
    g_min_p,
    g_cat,
    g_bundle,
    g_facts,
    g_cutoff,
    g_w_url,
    g_extra_urls,
    g_s_url,
    g_memo,
    default_fee_rate=5.85,
    sheet_base_url="",
):
    sig_hash = hashlib.md5(str(g_sig).encode()).hexdigest()[:8]
    facts = g_facts or {}
    g_bundle_lbl = {"combo": "서로 다른 제품 조합 세트", "double": "동일 제품 2세트", "single": "단품"}.get(g_bundle, "단품")

    draft_from_mk1 = st.session_state.get("mk1_drafts", {}).get(g_sig, {}) or {}
    gosi_items = draft_from_mk1.get("gosi_items") or []
    seo_draft = st.session_state.get("seo_tab_drafts", {}).get(g_sig, {}) or {}

    st.subheader("🧭 스마트스토어센터 상품등록 1:1 따라하기 (실제 화면 순서)")
    st.caption(
        f"🔄 사이드바 선택 상품 자동 연동: **`{g_name}`** · 분류: `{g_cat}` · 구성: `{g_bundle_lbl}` · "
        f"판매가: `{int(g_s_price):,}원` · 배송비: `{int(g_ship):,}원`"
    )

    if g_w_url and str(g_w_url).startswith("http"):
        link_parts = [f"[🔗 도매처 원본 열기]({g_w_url})"]
        for ex_i, ex_u in enumerate(g_extra_urls or []):
            link_parts.append(f"[🔗 보조링크{ex_i + 1} 열기]({ex_u})")
        link_parts.append("[🏪 스마트스토어센터 열기](https://sell.smartstore.naver.com/)")
        st.caption("함께 열어둘 창: " + " · ".join(link_parts))

    top_c1, top_c2, top_c3 = st.columns([1.2, 1.0, 0.9])
    with top_c1:
        store_cs_phone = st.text_input(
            "☎️ 내 스토어 소비자 상담 / A/S 전화번호",
            value="070-0000-0000 (네이버 톡톡 문의 환영)",
            key="reg_global_cs_phone",
        )
    with top_c2:
        seller_code_prefix = st.text_input(
            "🏷️ 판매자 코드 앞자리 (선택)",
            value=str(g_vendor or "DM").replace(" ", "")[:10],
            key="reg_global_code_prefix",
        )
    with top_c3:
        expand_all = st.checkbox("전체 단계 펼쳐서 보기", value=False, key="reg_expand_all")

    # 진행 체크 상태 집계 (14개 핵심 구간)
    step_ids = [
        "s01_cat", "s02_name", "s03_price", "s04_stock", "s05_opt",
        "s06_img", "s07_detail", "s08_major", "s09_gosi", "s10_ship",
        "s11_ret", "s12_as", "s13_search", "s14_final",
    ]
    done_cnt = sum(1 for sid in step_ids if st.session_state.get(_rk(sig_hash, f"chk_{sid}"), False))
    st.progress(done_cnt / len(step_ids), text=f"📦 상품등록 완료 체크: {done_cnt} / {len(step_ids)} 단계 ({int(done_cnt / len(step_ids) * 100)}%)")

    def _chk_mark(sid):
        return "✅ " if st.session_state.get(_rk(sig_hash, f"chk_{sid}"), False) else "⬜ "

    # ---------------------------------------------------------
    # 1. 복사등록 / 카테고리
    # ---------------------------------------------------------
    with st.expander(f"{_chk_mark('s01_cat')}1. 복사등록 · 카테고리 • (최종 하위까지 선택)", expanded=expand_all):
        st.markdown("- **`복사등록`**: 비슷한 기존 상품을 복제할 때만 펼치세요. 첫 등록이면 닫아두시면 됩니다.")
        st.markdown("- **`카테고리 •`**: **`카테고리명 검색`** 탭에서 검색해 **가장 하위(최종) 카테고리까지** 선택하세요. (안 맞는 카테고리는 강제 이동·판매중지 사유가 될 수 있습니다.)")
        st.markdown("**검색해 볼 추천 키워드**")
        st.code(_suggest_category_search_kw(g_cat, g_name), language=None)
        if g_bundle == "combo":
            st.caption("ℹ️ 서로 다른 2종 조합 세트는 주력 구성품 또는 선물세트/혼합세트 최종 카테고리로 고르세요.")
        st.checkbox("1단계 완료 (최종 카테고리 선택)", key=_rk(sig_hash, "chk_s01_cat"))

    # ---------------------------------------------------------
    # 2. 예약구매 / 상품명
    # ---------------------------------------------------------
    with st.expander(f"{_chk_mark('s02_name')}2. 예약구매 · 상품명 • (100자 이내, SEO 상품명 복사)", expanded=expand_all):
        st.markdown("- **`예약구매`**: 기본값 **`설정안함`** 그대로 두세요.")
        st.markdown("- **`상품명 •`**: **`🎨 4번 메뉴 → 6번 탭 (SEO 추천 상품명 5가지)`**에서 고른 문구를 붙여넣으세요. (특수문자·중복단어·금지어 제외 권장)")
        clean_title_hint = re.sub(r"\[.*?\]|\(.*?\)|★|☆|♥|♡", " ", str(g_name or "")).strip()
        clean_title_hint = re.sub(r"\s+", " ", clean_title_hint)
        if g_bundle == "double":
            clean_title_hint = clean_title_hint.replace("1+1", "2세트 구성").strip()
            st.warning("⚠️ 동일 제품 2세트 구성은 무료증정 행사가 아니라면 `1+1` 대신 **`2세트 구성` / `총 OO개`**로 적는 편이 일반적으로 안전합니다.")
        if seo_draft.get("main_kw"):
            m_first = str(seo_draft["main_kw"]).split(",")[0].strip()
            if m_first and m_first not in clean_title_hint:
                clean_title_hint = f"{m_first} {clean_title_hint}"
        st.markdown("**기본 정리된 상품명 예시 (6번 탭의 5종 후보로 교체 권장)**")
        st.code(clean_title_hint[:100], language=None)
        st.checkbox("2단계 완료 (상품명 입력)", key=_rk(sig_hash, "chk_s02_name"))

    # ---------------------------------------------------------
    # 3. 판매가 · 즉시할인 · 판매기간 · 부가세
    # ---------------------------------------------------------
    with st.expander(f"{_chk_mark('s03_price')}3. 판매가 • · 즉시할인 · 판매기간 · 부가세 •", expanded=expand_all):
        est_fee = int(round(max(0, int(g_s_price)) * (float(default_fee_rate) / 100)))
        est_net = int(g_s_price) - int(g_w_price) - int(g_ship) - est_fee
        st.markdown("- **`판매가 •`**: **`💰 5번 메뉴 → 6번 탭 (심리가격 설계기)`**에서 계산한 금액을 넣으세요. (정가·할인가는 허위 과장 표기 금지)")
        st.code(str(max(0, int(g_s_price))), language=None)
        st.caption(f"시트 기준 참고 — 도매원가 {int(g_w_price):,}원 / 배송비 {int(g_ship):,}원 / 수수료 {default_fee_rate}% 가정 시 추정 순마진 **{est_net:,}원**")
        if int(g_min_p) > 0:
            st.error(f"🚨 **판매준수가 {int(g_min_p):,}원 주의:** **`즉시할인`**이나 쿠폰을 켜더라도 **최종 실결제가가 {int(g_min_p):,}원 미만**으로 내려가지 않게 설정하세요.")
        else:
            st.markdown("- **`즉시할인`**: 기본값 **`설정안함`** 유지 (할인 배지가 필요하면 마진을 확인한 뒤 `설정함`으로 변경)")
        st.markdown("- **`판매기간`**: 보통 **`설정안함`** 유지")
        tax_hint = facts.get("tax_type") or ("과세상품 (가공식품·공산품 통상 기준 — 도매처 표기 확인)" if "식품" in g_cat else "과세상품 (도매처 표기 확인)")
        st.markdown(f"- **`부가세 •`**: **`{tax_hint}`** *(미가공 농수산물 등만 `면세상품` 선택)*")
        st.checkbox("3단계 완료 (판매가·할인·부가세 확인)", key=_rk(sig_hash, "chk_s03_price"))

    # ---------------------------------------------------------
    # 4. N배송 · 재고수량
    # ---------------------------------------------------------
    with st.expander(f"{_chk_mark('s04_stock')}4. N배송 으로 판매하기 · 재고수량 •", expanded=expand_all):
        st.markdown("- **`N배송 으로 판매하기`**: 위탁판매는 기본값 **`설정안함`** 그대로 두세요.")
        st.markdown("- **`재고수량 •`**: 단품은 보통 **`999`**처럼 여유 있게 입력해 두고, 도매처 품절 시 수동으로 품절 처리합니다. *(아래 옵션을 켜면 옵션 재고수량 합계가 자동으로 적용됩니다.)*")
        st.code("999", language=None)
        st.checkbox("4단계 완료 (재고수량 입력)", key=_rk(sig_hash, "chk_s04_stock"))

    # ---------------------------------------------------------
    # 5. 옵션 (조합형 실제 화면 반영)
    # ---------------------------------------------------------
    with st.expander(f"{_chk_mark('s05_opt')}5. 옵션 (선택형 · 조합형 · 옵션목록으로 적용 ↓)", expanded=expand_all):
        st.markdown(
            "1. 단품 1종만 팔면 **`선택형: 설정안함`** 그대로 두세요.\n"
            "2. 구성·색상·수량별로 나눌 때는 **`선택형: 설정함`** → **`직접 입력하기`** → **`조합형`**을 선택합니다.\n"
            "3. **`옵션명 개수`**: 보통 **`1개`** (예: 옵션명 `구성 선택`) 선택 후, **`옵션값`**에 쉼표(`,`)로 구분해 입력합니다.\n"
            "4. 우측 **`+`** 또는 아래 **`옵션목록으로 적용 ↓`** 버튼을 누르면 목록 표가 생깁니다.\n"
            "5. 목록 표에서 각 줄의 **`옵션가`**·**`재고수량`**(예: `999`)·**`관리코드`**(도매처 상품코드)를 채웁니다. 여러 줄을 같이 바꿀 땐 체크박스 선택 후 **`선택목록 일괄수정`** 버튼을 쓰세요.\n"
            "6. **`직접입력형`**: 각인·문구 입력 상품이 아니면 **`설정안함`** 유지"
        )
        st.warning("⚠️ 화면 하단 경고대로 **`옵션가 0원`인 옵션이 모두 품절되면 상품 전체가 품절 상태**로 바뀝니다. 또한 대표가 대비 옵션 추가금 제한 기준(`변경된 옵션 제한기준` 링크)을 꼭 확인하세요. 세부 추가금 계산은 **`💰 5번 메뉴 → 4번 탭 (묶음세트 기획 스튜디오)`**에서 복사하세요.")
        if g_bundle == "double":
            st.code("옵션명: 구성 선택\n옵션값: 2세트 구성", language=None)
        elif g_bundle == "combo":
            st.code("옵션명: 구성 선택\n옵션값: 조합세트(구성1+구성2)", language=None)
        else:
            st.code("옵션명: 구성 선택\n옵션값: 실속 단품, 추천 풀패키지", language=None)
        st.checkbox("5단계 완료 (옵션 설정 또는 설정안함 확인)", key=_rk(sig_hash, "chk_s05_opt"))

    # ---------------------------------------------------------
    # 6. 상품이미지 / 동영상
    # ---------------------------------------------------------
    with st.expander(f"{_chk_mark('s06_img')}6. 상품이미지/동영상 • (대표이미지 · 추가이미지 0/9)", expanded=expand_all):
        st.markdown(
            "- **`대표이미지 •` (권장 `1000 × 1000`):** **`🎨 4번 메뉴 → 4번 탭`**에서 **`🧹 블로그 본문용 (배지 없는 EXIF 세탁 모드)`**로 저장한 깔끔한 `1000×1000` 정사각형 PNG를 올리는 편이 검색 노출 가이드상 통상 유리합니다.\n"
            "- **`추가이미지 (최대 9개)`:** **`4번 메뉴 → 4번 탭`**에서 만든 **배지 합성 썸네일**과 구성품·측면·패키지·라벨 사진을 올리세요. (정지 이미지만 지원: `jpg, jpeg, gif, png, bmp`)\n"
            "- **`동영상 / 동영상 타이틀(20자)`:** 선택 사항입니다. 영상이 없다면 비워두셔도 등록됩니다."
        )
        if "식품" in g_cat:
            st.caption("ℹ️ 실존 브랜드 상품 이미지는 도매처 상세의 **온라인 판매 및 이미지 사용 허용 여부**를 먼저 확인하세요.")
        st.checkbox("6단계 완료 (대표·추가이미지 업로드)", key=_rk(sig_hash, "chk_s06_img"))

    # ---------------------------------------------------------
    # 7. 상세설명 (스마트에디터 ONE 조립 순서)
    # ---------------------------------------------------------
    with st.expander(f"{_chk_mark('s07_detail')}7. 상세설명 • (스마트에디터 ONE 이미지·문구 배치 순서)", expanded=expand_all):
        st.markdown(
            "상세설명 칸을 펼쳐 에디터에서 **위에서 아래 순서대로** 아래 탭에서 만든 PNG와 문구를 배치하세요.\n\n"
            "1. **[맨 위 · 3초 시선 고정]** **`🎨 4번 메뉴 → 3번 탭`** — `3초 후킹 브릿지` PNG\n"
            "2. **[상단 요약]** **`🎨 4번 메뉴 → 1번 탭`** — `5종 단품 인포그래픽` PNG (`① 기본형` 또는 `② 비교형` · `④ Q&A형`, 리뷰 없는 초기엔 `③ 후기형` 제외)\n"
            "3. **[세트 비교 · 선택]** **`💰 5번 메뉴 → 4번 탭`** — `묶음세트 구성 한눈에 보기` PNG\n"
            "4. **[본문 · 상품 정보]** 도매처 상세 이미지(사용 허용 확인 후) + **`4번 메뉴 → 1번 탭`**의 **`네이버 상세페이지 작성 참고 포인트`** 문구를 텍스트로 직접 보완\n"
            "5. **[하단 필수 · 클레임 방어]** **`🎨 4번 메뉴 → 5번 탭`** — **`③ 클레임방어 필독 배너`** PNG + **`① 상시 공지 배너`** PNG *(명절·연휴 전엔 `② 연휴 공지` 추가)*"
        )
        if "식품" in g_cat:
            st.warning("🥫 일반식품 상세 문구에 `혈관`, `콜레스테롤`, `다이어트`, `면역력` 같은 기능성 표현을 쓰지 마세요. 맛·향·요리 활용·보관법·선물 구성과 필수 라벨 정보(텍스트) 중심으로 적습니다.")
        st.checkbox("7단계 완료 (상세설명 작성)", key=_rk(sig_hash, "chk_s07_detail"))

    # ---------------------------------------------------------
    # 8. 상품 주요정보 · N 사이즈
    # ---------------------------------------------------------
    with st.expander(f"{_chk_mark('s08_major')}8. 상품 주요정보 • · N 사이즈 (기본값 '국산' 함정 주의!)", expanded=expand_all):
        st.error("⚠️ 접힌 화면 기본값이 **`원산지(국산) / 신상품`**으로 잡혀 있습니다. **수입산·외국산 제품**이라면 반드시 펼쳐서 실제 원산지로 고치세요!")
        origin_default = "국내산" if facts.get("origin") == "국내산" else "수입산 (실제 제조국·수입사 확인 선택)"
        st.markdown(
            f"- **`원산지`**: `{origin_default}` *(혼합·복수 원산지나 가공식품은 실제 라벨 기준 확인)*\n"
            "- **`브랜드 / 제조사 / 모델명`**: **`📅 1번 메뉴 → 8번 탭`**의 표준 세트를 참고하세요. (권리 확인 전·비브랜드는 브랜드 칸 비워두기 권장)\n"
            "- **`인증정보`**: 배터리·USB·어린이·생활화학제품은 **`📅 1번 메뉴 → 5번 탭`** 기준 KC/전파/신고번호 유효성 확인 후 입력\n"
            "- **`N 사이즈`**: 의류·신발 사이즈 가이드가 아니면 **`설정안함`** 유지"
        )
        st.checkbox("8단계 완료 (원산지·제조사·인증 확인)", key=_rk(sig_hash, "chk_s08_major"))

    # ---------------------------------------------------------
    # 9. 상품정보제공고시 • (가공식품 실제 화면 14항목 1:1 매핑!)
    # ---------------------------------------------------------
    gosi_groups = [
        "가공식품",
        "스포츠용품",
        "가구 (침대/소파/싱크대/DIY제품)",
        "소형전자 / 디지털 / 계절가전",
        "주방용품",
        "기타 재화",
    ]
    def_grp = _default_gosi_group(g_cat, g_name)
    def_grp_idx = gosi_groups.index(def_grp) if def_grp in gosi_groups else 0

    with st.expander(f"{_chk_mark('s09_gosi')}9. 상품정보제공고시 • (⭐ 가공식품 14항목 실제 화면 순서 1:1 복사)", expanded=True):
        st.markdown("- **`설정여부 •`**: **`설정함`** 유지 *(같은 상품군을 반복 등록할 땐 저장해 둔 **`상품정보제공고시 템플릿`**을 쓰면 빠릅니다.)*")
        sel_grp = st.selectbox(
            "스마트스토어 `상품군 •` 드롭다운 선택 (사이드바 상품 자동 매칭)",
            gosi_groups,
            index=def_grp_idx,
            key=_rk(sig_hash, "gosi_grp_sel"),
        )

        if sel_grp == "가공식품":
            st.error("🚫 **`상품상세 참조로 전체 입력` 체크박스는 누르지 마세요!** 식품류는 아래 필수 항목을 라벨 기준으로 직접 채워야 합니다.")
            pf = _build_processed_food_fields(g_name, g_bundle, facts, gosi_items, store_cs_phone)

            if pf["has_photo"]:
                st.success(f"📸 **`4번 메뉴 → 1번 탭` 사진 추출 데이터({len(gosi_items)}종)를 자동으로 채웠습니다!** 등록 전 원본 고화질 상세표·실물 라벨과 작은 글씨 숫자만 한 번 더 대조하세요.")
            else:
                st.info("💡 **`🎨 4번 메뉴 → 1번 탭`**에서 제품 라벨·정보표 사진을 올려 생성하시면 아래 14개 칸이 자동으로 채워집니다!")

            if g_bundle == "combo":
                st.warning("🎁 **서로 다른 제품 조합 세트:** 아래 각 칸에 `[구성 1]`과 `[구성 2]`가 섞이지 않게 분리되어 있습니다. 두 제품의 원재료·영양성분·소비기한·소재지를 모두 붙여넣으세요.")

            ordered_fields = [
                ("① 제품명 •", pf["제품명"], ""),
                ("② 식품의 유형 •", pf["식품의 유형"], ""),
                ("③ 생산자 •", pf["생산자"], ""),
                ("④ 소재지 •", pf["소재지"], "수입품은 생산자, 수입자 및 제조국까지 함께 기재"),
                ("⑤ 제조연월일 • (`직접입력` 라디오 선택 권장)", pf["제조연월일"], "캘린더 대신 `직접입력`을 누르고 입력"),
                ("⑥ 소비기한 또는 품질유지기한 • (`직접입력` 라디오 선택 권장)", pf["소비기한 또는 품질유지기한"], "입고 로트마다 달라질 수 있어 날짜 고정보다 수시 입고 문구 권장"),
                ("⑦ 포장단위별 내용물의 용량(중량), 수량 •", pf["포장단위별 내용물의 용량(중량), 수량"], ""),
                ("⑧ 포장단위별 수량 •", pf["포장단위별 수량"], ""),
                ("⑨ 원재료명 (원산지 표시 포함) 및 함량 •", pf["원재료명 및 함량"], "함량은 표시대상 식품에 한함"),
                ("⑩ 영양성분 • (`직접입력` 또는 `해당사항 없음`)", pf["영양성분"], "영양성분 표시대상 식품이면 `직접입력` 선택 후 붙여넣기"),
                ("⑪ 소비자안전을 위한 주의사항 •", pf["소비자안전을 위한 주의사항"], "알레르기·동일시설·보관법·개봉 주의·1399 신고 포함"),
                ("⑫ 소비자 상담 관련 전화번호 •", pf["소비자 상담 관련 전화번호"], "스토어 CS 번호 입력 (필요 시 제조사 고객센터 병기)"),
            ]
            for f_label, f_val, f_tip in ordered_fields:
                st.markdown(f"**{f_label}**" + (f"  <small style='color:#64748b'>— {f_tip}</small>" if f_tip else ""), unsafe_allow_html=True)
                st.code(str(f_val), language=None)

            st.markdown(
                "- **유전자변형식품에 해당하는 경우의 표시 •**: 실제 제품 라벨에 `유전자변형식품` 표시가 있을 때만 체크하세요. (해당 없으면 미체크)\n"
                f"- **수입식품의 경우 •**: `수입식품안전관리특별법에 따른 수입신고를 필함` 체크박스는 **수입식품**일 때만 체크하세요. "
                f"{'(현재 정보상 수입식품 가능성이 있어 보입니다 — 라벨 확인 필수!)' if pf['import_detected'] else '(국내 제조 식품이면 미체크)'}\n"
                "- **맨 아래 법정 안내 라디오 5개** (`제품하자·오배송...` ~ `소비자피해보상의 처리...`): **기본값이 이미 선택**되어 있으니 특수한 경우가 아니면 그대로 두세요."
            )
        else:
            st.markdown(
                f"선택한 상품군(**`{sel_grp}`**)은 스마트스토어 화면에 뜨는 해당 항목별로 채우세요. "
                "비식품 공산품은 `품명 및 모델명`·`KC인증정보`·`제조자/제조국`·`A/S 책임자와 전화번호`가 핵심입니다."
            )
            nonfood_block = (
                f"• 품명 및 모델명: {g_short_name} (상세참조)\n"
                f"• KC 인증정보: 인증 대상 여부 확인 후 번호 입력 (비대상은 해당없음)\n"
                f"• 크기·중량 / 색상 / 재질: 도매처 상세 확인 입력\n"
                f"• 제조자(수입자): 협력사 / 도매처 상세 확인\n"
                f"• 제조국: 실제 제조국 확인 입력\n"
                f"• A/S 책임자와 전화번호: {store_cs_phone}"
            )
            st.code(nonfood_block, language=None)
            if draft_from_mk1.get("gosi_text"):
                st.markdown("**📸 사진에서 추출해 둔 참고 정보 (`4번 메뉴 → 1번 탭`)**")
                st.code(draft_from_mk1["gosi_text"], language=None)
            st.caption("※ 맨 아래 법정 안내 라디오 5개는 기본 선택값을 그대로 두시면 됩니다.")

        st.checkbox("9단계 완료 (상품정보제공고시 입력)", key=_rk(sig_hash, "chk_s09_gosi"))

    # ---------------------------------------------------------
    # 10. 배송 • (기본값 '묶음배송불가 / 무료' 함정 주의!)
    # ---------------------------------------------------------
    with st.expander(f"{_chk_mark('s10_ship')}10. 배송 • (기본값 '묶음배송불가 / 무료' 확인 필수!)", expanded=expand_all):
        st.warning("⚠️ 접힌 화면 기본값이 **`일반배송 / 택배 / 묶음배송불가 / 무료 / 출고지(상품출고지)`**입니다. 반드시 펼쳐서 아래 4가지를 확인하세요.")
        if facts.get("bundle_unverified"):
            st.error("🚨 메모에 **`합배송 미확인`** 표시가 있습니다! 도매처 장바구니에서 2개/조합 담았을 때 배송비가 1회인지 2회인지 꼭 확인하세요.")
        st.markdown(
            f"- **묶음배송**: 동일 출고지 합배송 가능 시에만 `가능`, 부피·파손·다른 공급사 조합이면 **`불가`** 유지 (`💰 5번 메뉴 → 5번 탭` 참고)\n"
            f"- **배송비 종류**: 판매가에 배송비({int(g_ship):,}원)를 포함했으면 **`무료`**, 별도로 받으면 **`유료`({int(g_ship):,}원)** 선택\n"
            "- **결제방식 / 수량별 부과**: 도매처가 1개마다 배송비를 중복 청구하면 `수량별 반복부과` 설정\n"
            "- **제주/도서산간 추가배송비**: 통상 **제주 3,000원 / 도서산간 3,000~5,000원** 추가 설정 (역마진 방지)\n"
            f"- **출고지 / 출고 안내**: 해당 도매처 출고지 기준 ({g_cutoff})"
        )
        st.checkbox("10단계 완료 (배송비·묶음·도서산간 확인)", key=_rk(sig_hash, "chk_s10_ship"))

    # ---------------------------------------------------------
    # 11. 반품/교환 • (기본값 0원 함정 주의!)
    # ---------------------------------------------------------
    with st.expander(f"{_chk_mark('s11_ret')}11. 반품/교환 • (기본값 '반품배송비 0원' 반드시 수정!)", expanded=expand_all):
        one_way = int(g_ship) if int(g_ship) > 0 else 3000
        round_trip = one_way * 2
        st.error(f"🚨 접힌 화면 기본값이 **`반품배송비(0원) / 교환배송비(0원)`**입니다! 0원으로 저장하면 단순변심 반품 시 배송비를 청구할 수 없습니다.")
        st.markdown(
            f"- **반품배송비(편도):** **`{one_way:,}원`** *(초도 무료배송이면 네이버가 보통 초도+반품 왕복 `{round_trip:,}원`으로 처리합니다 — 도매처 반품 회수비가 3,500원이면 `3,500원` 등 실제 금액 확인)*\n"
            f"- **교환배송비(왕복):** **`{round_trip:,}원`** *(도매처 기준 왕복 운임 확인 후 입력)*\n"
            "- **반품교환지:** 반드시 **실제 회수받을 도매처 반품 주소**로 지정하세요."
        )
        st.caption("※ 정확한 정산 금액은 **`📦 3번 메뉴 → 5번 탭 (반품 택배비 정산기)`**에서 확인하세요.")
        st.checkbox("11단계 완료 (반품·교환 배송비 및 주소 수정)", key=_rk(sig_hash, "chk_s11_ret"))

    # ---------------------------------------------------------
    # 12. A/S, 특이사항 • / 추가상품 / 구매·리뷰 혜택 조건
    # ---------------------------------------------------------
    with st.expander(f"{_chk_mark('s12_as')}12. A/S, 특이사항 • · 추가상품 · 구매/리뷰 혜택 조건", expanded=expand_all):
        st.markdown("- **`A/S, 특이사항 •`**: 소비자 상담 전화번호와 안내 문구 입력")
        as_note = (
            "초기 불량·파손·오배송은 수령 후 사진(택배 송장+박스+상품)과 함께 네이버 톡톡으로 접수해 주세요."
            if "식품" in g_cat
            else "초기 불량·오배송은 수령 후 사진·영상과 함께 네이버 톡톡으로 접수해 주세요."
        )
        st.code(f"전화번호: {store_cs_phone}\n안내: {as_note}", language=None)
        st.markdown(
            "- **`추가상품`**: 본품 외에 쇼핑백·파우치 등을 같이 팔 때만 `설정함` (`💰 5번 메뉴 → 4·5번 탭` 참고)\n"
            "- **`구매/리뷰 혜택 조건`**: 리뷰 적립금을 줄 때만 `설정함` (일반 텍스트/포토·동영상 포인트는 **`📦 3번 메뉴 → 9번 탭`** 카드 금액과 일치시키세요)"
        )
        st.checkbox("12단계 완료 (A/S 및 추가/리뷰 혜택 확인)", key=_rk(sig_hash, "chk_s12_as"))

    # ---------------------------------------------------------
    # 13. 검색설정 (태그 10개) · 판매자 코드
    # ---------------------------------------------------------
    with st.expander(f"{_chk_mark('s13_search')}13. 검색설정 (태그 10개) · 판매자 코드", expanded=expand_all):
        st.markdown("- **`검색설정`**: **`설정함`**으로 열고 **`🎨 4번 메뉴 → 6번 탭`**의 **`검색어 태그 10개`**(쉼표 구분)를 붙여넣으세요.")
        code_hint = f"{seller_code_prefix}_{g_bundle[:1].upper()}_{sig_hash[:5].upper()}"
        st.markdown("- **`판매자 코드`**: 발주할 때 어느 도매처 상품인지 바로 찾도록 관리 코드를 적어두면 편리합니다.")
        st.code(code_hint, language=None)
        st.checkbox("13단계 완료 (태그 10개·판매자 코드 입력)", key=_rk(sig_hash, "chk_s13_search"))

    # ---------------------------------------------------------
    # 14. 노출 채널 • · 검색품질 체크 · 저장 및 시트 기록
    # ---------------------------------------------------------
    with st.expander(f"{_chk_mark('s14_final')}14. 노출 채널 • · 쇼핑 상품정보 검색품질 체크 · 저장 후 마무리", expanded=expand_all):
        st.markdown(
            "- **`채널명 •`**: **`스마트스토어`** 체크 유지\n"
            "- **`스마트스토어전용 상품명 사용`**: 보통 **체크 해제** 유지 (위 `상품명 •`과 동일하게 노출)\n"
            "- **`가격비교 사이트 등록`**: **`네이버쇼핑`** 체크 유지 *(반영까지 통상 2~8시간, 지연 시 최대 1~2일)*\n"
            "- **`전시상태 •`**: **`전시중`** *(검토 중이면 임시로 `전시중지`)*\n"
            "- **`알림받기 동의 고객 전용상품 / 공지사항`**: 기본값 **`설정안함`** 유지\n"
            "- **마지막 필수:** 저장하기 전에 우측 하단 **`쇼핑 상품정보 검색품질 체크`** 버튼을 눌러 누락·감점 항목을 고친 뒤 **`저장하기`**를 누르세요.\n"
            f"- **등록 직후 마무리:** 생성된 스토어 상품 URL을 [구글 시트]({sheet_base_url}/edit)의 `스마트스토어링크` 열에 적고 앱 사이드바 **`🔄 구글 시트 데이터 새로고침`**을 누르면 **`UTM 추적링크`·`인포그래픽`·`품절 스캔`**까지 모두 연결됩니다."
        )
        st.checkbox("14단계 완료 (검색품질 체크 및 저장 완료!)", key=_rk(sig_hash, "chk_s14_final"))
