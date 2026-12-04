import io
import hashlib
import streamlit as st
from config import load_config, save_config
from extractor import extract_batch_with_gemini, prepare_image
from google_sheets import send_batch_to_google_sheets

MAX_BATCH_SIZE = 5

st.set_page_config(
    page_title="ScanJudicial - Mandados & Carimbos",
    page_icon="⚖️",
    layout="centered",
    initial_sidebar_state="collapsed"
)

# Estilização CSS para visual moderno e responsivo em celular
st.markdown("""
<style>
    .main-header {
        text-align: center;
        padding: 0.4rem 0 0.8rem 0;
    }
    .main-title {
        font-size: 1.8rem;
        font-weight: 800;
        background: linear-gradient(135deg, #2563eb, #8b5cf6);
        -webkit-background-clip: text;
        -webkit-text-fill-color: transparent;
        margin-bottom: 0.2rem;
    }
    .sub-title {
        color: #64748b;
        font-size: 0.9rem;
    }
    .stButton>button {
        width: 100%;
        border-radius: 12px;
        font-weight: 700;
        padding: 0.55rem 1rem;
    }
</style>
""", unsafe_allow_html=True)

# Carrega configurações locais ou de st.secrets (para Streamlit Cloud)
cfg = load_config()

def get_secret_or_cfg(secret_key: str, cfg_key: str, default: str = "") -> str:
    try:
        if secret_key in st.secrets:
            return str(st.secrets[secret_key])
    except Exception:
        pass
    return str(cfg.get(cfg_key, default) or "")

# Prioriza Streamlit Secrets se existirem (para deploy na nuvem)
gemini_key = get_secret_or_cfg("GEMINI_API_KEY", "gemini_api_key")
webhook_url = get_secret_or_cfg("WEBHOOK_URL", "webhook_url")
spreadsheet_url = get_secret_or_cfg("SPREADSHEET_URL", "spreadsheet_url")
model_name = get_secret_or_cfg("MODEL_NAME", "model_name", "gemini-3-flash-preview") or "gemini-3-flash-preview"

# Inicializa estado da sessão para lote de até 5 documentos
if "batch_queue" not in st.session_state:
    st.session_state["batch_queue"] = []
if "seen_hashes" not in st.session_state:
    st.session_state["seen_hashes"] = set()

# BARRA LATERAL: CONFIGURAÇÕES
with st.sidebar:
    st.header("⚙️ Configurações")
    gemini_key_input = st.text_input("Chave Google Gemini", value=gemini_key, type="password")
    webhook_url_input = st.text_input("Webhook Google Sheets", value=webhook_url)
    model_options = ["gemini-3-flash-preview", "gemini-3.1-flash-lite", "gemini-flash-lite-latest"]
    default_idx = model_options.index(model_name) if model_name in model_options else 0
    model_input = st.selectbox("Modelo Gemini", model_options, index=default_idx)

    if st.button("Salvar Configurações"):
        save_config({
            "gemini_api_key": gemini_key_input.strip(),
            "webhook_url": webhook_url_input.strip(),
            "model_name": model_input,
        })
        gemini_key = gemini_key_input.strip()
        webhook_url = webhook_url_input.strip()
        model_name = model_input
        st.success("Configurações salvas!")

    if spreadsheet_url and "SEU_SPREADSHEET_ID" not in spreadsheet_url:
        st.markdown("---")
        st.markdown(f"[📊 Abrir Planilha Oficial]({spreadsheet_url})")

# CABEÇALHO
st.markdown("""
<div class="main-header">
    <div class="main-title">⚖️ ScanJudicial</div>
    <div class="sub-title">Leitor Inteligente de Mandados (DATA • JUDICIAL • SEI)</div>
</div>
""", unsafe_allow_html=True)

def _extract_image_from_upload(file_name: str, raw_bytes: bytes) -> bytes | None:
    if file_name.lower().endswith(".pdf"):
        import pypdf
        reader = pypdf.PdfReader(io.BytesIO(raw_bytes))
        if len(reader.pages) > 0 and len(reader.pages[0].images) > 0:
            raw_img = reader.pages[0].images[0].data
            return prepare_image(raw_img)
        st.error(f"O PDF '{file_name}' não contém imagem legível.")
        return None
    return prepare_image(raw_bytes)

def _add_to_batch(name: str, img_bytes: bytes):
    digest = hashlib.md5(img_bytes).hexdigest()
    if digest in st.session_state["seen_hashes"]:
        st.info(f"'{name}' já está no lote.")
        return
    if len(st.session_state["batch_queue"]) >= MAX_BATCH_SIZE:
        st.warning(f"Limite máximo de {MAX_BATCH_SIZE} documentos por lote atingido!")
        return
    st.session_state["seen_hashes"].add(digest)
    st.session_state["batch_queue"].append({
        "id": digest[:10],
        "name": name,
        "image_bytes": img_bytes,
        "status": "pending",
        "data": {"data_recebimento": "", "numero_processo": "", "processo_sei": ""},
    })

# ABAS: UPLOAD/CÂMERA NATIVA (ALTA NITIDEZ) PRIMEIRO, CÂMERA AO VIVO DEPOIS
tab_upload, tab_camera = st.tabs(["📸 Foto / Arquivos (Alta Nitidez - Recomendado)", "🎥 Câmera Rápida do Navegador"])

with tab_upload:
    st.info("📱 **Dica no celular:** toque em **Browse files** → **Câmera** para tirar a foto com o autofoco em alta resolução (muito mais nítido para ler o número do processo e o SEI manuscrito!).")
    uploaded_files = st.file_uploader(
        "Tire fotos pela câmera do aparelho ou selecione até 5 fotos/PDFs",
        type=["jpg", "jpeg", "png", "webp", "pdf"],
        accept_multiple_files=True,
    )
    if uploaded_files:
        if st.button(f"➕ Adicionar {min(len(uploaded_files), MAX_BATCH_SIZE)} Arquivo(s) ao Lote", type="primary"):
            for uf in uploaded_files[:MAX_BATCH_SIZE]:
                if len(st.session_state["batch_queue"]) >= MAX_BATCH_SIZE:
                    break
                try:
                    img_bytes = _extract_image_from_upload(uf.name, uf.getvalue())
                    if img_bytes:
                        _add_to_batch(uf.name, img_bytes)
                except Exception as e:
                    st.error(f"Erro em '{uf.name}': {e}")
            st.rerun()

with tab_camera:
    st.caption("⚠️ A câmera embutida do navegador pode gerar imagens mais borradas no celular. Prefira a primeira aba sempre que possível.")
    camera_photo = st.camera_input("Fotografar Mandado Judicial")
    if camera_photo is not None:
        if st.button(f"➕ Adicionar Foto ao Lote ({len(st.session_state['batch_queue'])}/{MAX_BATCH_SIZE})", type="primary"):
            try:
                prepared = prepare_image(camera_photo.getvalue())
                _add_to_batch(f"Câmera #{len(st.session_state['batch_queue']) + 1}", prepared)
                st.rerun()
            except Exception as e:
                st.error(f"Erro ao processar foto: {e}")

# PAINEL DO LOTE
queue = st.session_state["batch_queue"]
if queue:
    st.markdown("---")
    st.subheader(f"📚 Lote Atual ({len(queue)}/{MAX_BATCH_SIZE})")

    cols = st.columns(len(queue))
    for idx, item in enumerate(queue):
        with cols[idx]:
            st.image(item["image_bytes"], caption=f"#{idx + 1} ({item['status']})", use_container_width=True)
            if st.button("✖ Remover", key=f"rm_{item['id']}_{idx}"):
                removed = queue.pop(idx)
                st.session_state["seen_hashes"].discard(
                    hashlib.md5(removed["image_bytes"]).hexdigest()
                )
                st.rerun()

    col_ext, col_clr = st.columns([3, 1])
    with col_ext:
        pending_indices = [i for i, it in enumerate(queue) if it["status"] in ("pending", "error")]
        extract_clicked = st.button(
            f"✨ Extrair Dados do Lote ({len(pending_indices)} pendente(s))",
            type="primary",
            disabled=len(pending_indices) == 0,
        )
    with col_clr:
        if st.button("🗑️ Limpar"):
            st.session_state["batch_queue"] = []
            st.session_state["seen_hashes"] = set()
            st.rerun()

    if extract_clicked:
        if not gemini_key:
            st.error("Chave do Gemini não configurada! Abra a barra lateral (>) ou configure nos Secrets do Streamlit.")
        else:
            with st.spinner(f"🤖 Extraindo dados de {len(pending_indices)} documento(s) em 1 chamada..."):
                try:
                    imgs = [queue[i]["image_bytes"] for i in pending_indices]
                    results = extract_batch_with_gemini(imgs, gemini_key, model_name)
                    for pos, q_idx in enumerate(pending_indices):
                        queue[q_idx]["data"] = results[pos] if pos < len(results) else {}
                        queue[q_idx]["status"] = "extracted"
                    st.toast("Extração do lote concluída!", icon="✨")
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro na extração: {e}")

    # REVISÃO E ENVIO PARA A PLANILHA OFICIAL
    extracted_items = [(i, it) for i, it in enumerate(queue) if it["status"] in ("extracted", "sent")]
    if extracted_items:
        st.markdown("---")
        st.subheader("📝 Revisão e Gravação na Planilha Oficial")

        with st.form("form_lote"):
            edited_rows = []
            for idx, item in extracted_items:
                d = item.get("data", {})
                badge = " ✅ Gravado" if item["status"] == "sent" else ""
                st.markdown(f"**Documento #{idx + 1} — {item['name']}{badge}**")
                c1, c2, c3 = st.columns(3)
                with c1:
                    val_data = st.text_input("1. DATA", value=d.get("data_recebimento", ""), key=f"data_{item['id']}_{idx}")
                with c2:
                    val_jud = st.text_input("2. JUDICIAL", value=d.get("numero_processo", ""), key=f"jud_{item['id']}_{idx}")
                with c3:
                    val_sei = st.text_input("3. SEI", value=d.get("processo_sei", ""), key=f"sei_{item['id']}_{idx}")
                edited_rows.append((idx, {
                    "data": val_data.strip(),
                    "judicial": val_jud.strip(),
                    "sei": val_sei.strip(),
                }))

            submit_all = st.form_submit_button("🚀 Gravar Todos na Planilha Oficial (DATA, JUDICIAL, SEI)", type="primary")
            if submit_all:
                if not webhook_url or "SEU_SCRIPT_ID" in webhook_url:
                    st.error("URL do Webhook não configurada! Abra a barra lateral (>) ou configure nos Secrets.")
                else:
                    rows_to_send = []
                    sent_indices = []
                    for idx, row_dict in edited_rows:
                        queue[idx]["data"] = {
                            "data_recebimento": row_dict["data"],
                            "numero_processo": row_dict["judicial"],
                            "processo_sei": row_dict["sei"],
                        }
                        if queue[idx]["status"] != "sent":
                            rows_to_send.append(row_dict)
                            sent_indices.append(idx)

                    if not rows_to_send:
                        st.info("Todos os documentos deste lote já foram gravados na planilha.")
                    else:
                        with st.spinner(f"Enviando {len(rows_to_send)} registro(s) para a Planilha Oficial..."):
                            res = send_batch_to_google_sheets(webhook_url, rows_to_send)
                            if res.get("success"):
                                for idx in sent_indices:
                                    queue[idx]["status"] = "sent"
                                st.balloons()
                                st.success(f"✅ {len(rows_to_send)} registro(s) gravado(s) com sucesso nas colunas **DATA, JUDICIAL e SEI**!")
                                if spreadsheet_url and "SEU_SPREADSHEET_ID" not in spreadsheet_url:
                                    st.markdown(f"[👉 Abrir Planilha Oficial para Conferir]({spreadsheet_url})")
                            else:
                                st.error(f"Erro ao gravar: {res.get('message')}")
