import os
import json
import base64
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, Optional
from PIL import Image, ImageOps, ImageEnhance
import io

SYSTEM_INSTRUCTION = """
Você é um especialista em OCR de alta precisão para documentos judiciais, carimbos processuais e anotações manuscritas de protocolo (Mandados de Notificação, Citação, Intimação, etc.).
Sua tarefa é analisar a imagem fornecida e extrair EXCLUSIVAMENTE 3 informações, transcrevendo cada dígito com precisão absoluta (NUNCA invente, arredonde ou substitua dígitos; leia dígito por dígito):

1. "data_recebimento" (Coluna: DATA): A data em que o mandado foi recebido, identificada especificamente no carimbo de recepção (geralmente com o texto "RECEBIDO EM: DD/MM/AAAA", muitas vezes manuscrito). Retorne no formato DD/MM/AAAA.
2. "numero_processo" (Coluna: JUDICIAL): O número do processo judicial no padrão CNJ (exatamente no formato NNNNNNN-DD.AAAA.J.TR.OOOO, por exemplo "0001234-56.2026.8.00.0001").
   - ATENÇÃO AO LOCAL: Ele aparece logo após os rótulos "Processo:", "Processo nº:", "PROCESSO:", "processo:", "Autos:", "AUTOS:", "autos:" ou "Autos nº:" (independentemente de estar em maiúsculas ou minúsculas).
   - Leia com atenção redobrada os dígitos parecidos (0/8, 6/8, 3/8, 5/6, 1/7, 4/9) e preserve toda a pontuação e dígitos verificadores exatamente como impressos.
3. "processo_sei" (Coluna: SEI): O número do processo SEI anotado no papel (geralmente manuscrito na página, PODENDO ESTAR ESCRITO NA VERTICAL nas margens/laterais ou na horizontal). Ele possui números antes da barra e termina obrigatoriamente na estrutura "/XXXX-XX", onde "XXXX" são 4 dígitos referentes ao ano (ex: 2025, 2026) e "XX" são 2 dígitos finais (exemplos: "00610489.001712/2025-06" ou "001712/2025-06"). Leia com extrema atenção inclusive textos inclinados ou escritos na vertical (90 graus). Se não houver número SEI na página, retorne "".

Retorne APENAS um JSON válido estritamente nesta ordem e com estas 3 chaves:
{
  "data_recebimento": "...",
  "numero_processo": "...",
  "processo_sei": "..."
}
"""

_GENAI_CLIENTS: Dict[str, Any] = {}

def _get_genai_client(api_key: str):
    client = _GENAI_CLIENTS.get(api_key)
    if client is None:
        from google import genai
        from google.genai import types
        # Timeout estrito de 25s por tentativa para nunca travar por minutos
        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=25000),
        )
        _GENAI_CLIENTS[api_key] = client
    return client

def _normalize_extracted_dict(item: Any) -> Dict[str, Any]:
    if not isinstance(item, dict):
        item = {}
    return {
        "data_recebimento": item.get("data_recebimento") or "",
        "numero_processo": item.get("numero_processo") or "",
        "processo_sei": item.get("processo_sei") or "",
    }

def _is_valid_cnj(cnj: str) -> bool:
    """Valida o dígito verificador (DD) de um número CNJ NNNNNNN-DD.AAAA.J.TR.OOOO pelo módulo 97."""
    digits = re.sub(r"\D", "", cnj or "")
    if len(digits) != 20:
        return False
    nnnnnnn = digits[:7]
    dd = int(digits[7:9])
    rest = digits[9:]  # AAAAJTROOOO (11 dígitos)
    expected_dd = 98 - (int(nnnnnnn + rest + "00") % 97)
    return dd == expected_dd

def _make_left_margin_crop(image_bytes: bytes) -> Optional[bytes]:
    """Recorta a margem esquerda (30% da largura) e gira 90° horário para deixar o SEI vertical na horizontal."""
    try:
        img = Image.open(io.BytesIO(image_bytes))
        w, h = img.size
        crop = img.crop((0, 0, int(w * 0.32), h))
        rotated = crop.rotate(-90, expand=True)
        out = io.BytesIO()
        rotated.save(out, format="JPEG", quality=90)
        return out.getvalue()
    except Exception:
        return None

def _extract_single_document(
    image_bytes: bytes,
    api_key: str,
    model_name: str = "gemini-3-flash-preview",
    thinking_budget: int = 512,
    extra_hint: str = "",
) -> Dict[str, Any]:
    """Extrai os 3 campos de um único documento com alta precisão."""
    active_models = [
        "gemini-3-flash-preview",
        "gemini-3.1-flash-lite",
        "gemini-flash-lite-latest",
    ]
    if model_name not in active_models:
        model_name = "gemini-3-flash-preview"

    candidate_models = [model_name] + [m for m in active_models if m != model_name]

    from google.genai import types
    client = _get_genai_client(api_key)

    contents: list[Any] = [
        "Imagem 1 (Documento completo):",
        types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
    ]
    left_crop = _make_left_margin_crop(image_bytes)
    if left_crop:
        contents.append("Imagem 2 (Recorte ampliado da margem esquerda rotacionado na horizontal para facilitar a leitura do Processo SEI):")
        contents.append(types.Part.from_bytes(data=left_crop, mime_type="image/jpeg"))

    prompt = (
        "Transcreva dígito por dígito em JSON estrito na ordem: "
        "1. data_recebimento (carimbo 'RECEBIDO EM', formato DD/MM/AAAA); "
        "2. numero_processo (logo após 'Processo:', 'Processo nº:', 'Autos:' ou 'Autos nº:', em maiúsculas ou minúsculas, padrão CNJ NNNNNNN-DD.AAAA.J.TR.OOOO); "
        "3. processo_sei (anotado na página, geralmente na margem esquerda como mostrado na Imagem 2, formato .../XXXX-XX)."
    )
    if extra_hint:
        prompt += f"\nATENÇÃO EXTRA: {extra_hint}"
    contents.append(prompt)

    last_error = None
    for candidate in candidate_models:
        try:
            config_kwargs: Dict[str, Any] = {
                "system_instruction": SYSTEM_INSTRUCTION,
                "response_mime_type": "application/json",
                "temperature": 0.0,
            }
            if candidate.startswith("gemini-3"):
                config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=thinking_budget)
                config_kwargs["media_resolution"] = types.MediaResolution.MEDIA_RESOLUTION_HIGH

            response = client.models.generate_content(
                model=candidate,
                contents=contents,
                config=types.GenerateContentConfig(**config_kwargs),
            )

            raw_text = response.text.strip()
            if raw_text.startswith("```"):
                raw_text = re.sub(r"^```(?:json)?\n", "", raw_text)
                raw_text = re.sub(r"\n```$", "", raw_text)

            parsed = json.loads(raw_text)
            if isinstance(parsed, list):
                parsed = parsed[0] if parsed else {}
            return _normalize_extracted_dict(parsed)

        except Exception as e:
            last_error = e
            print(f"[Aviso] Modelo {candidate} falhou, tentando próximo fallback: {e}")

    raise RuntimeError(f"Erro ao analisar com Gemini: {str(last_error)}")

def extract_with_gemini(image_bytes: bytes, api_key: str, model_name: str = "gemini-3-flash-preview") -> Dict[str, Any]:
    """
    Analisa 1 imagem com validação automática do dígito verificador CNJ (Módulo 97).
    """
    if not api_key:
        raise ValueError("Chave de API do Gemini não configurada. Configure em Configurações.")

    result = _extract_single_document(image_bytes, api_key, model_name=model_name, thinking_budget=512)

    # Se o número CNJ extraído falhar na validação matemática Módulo 97, faz 1 releitura focada
    cnj = result.get("numero_processo", "")
    if cnj and not _is_valid_cnj(cnj):
        retry = _extract_single_document(
            image_bytes,
            api_key,
            model_name=model_name,
            thinking_budget=1536,
            extra_hint=(
                f"A leitura anterior '{cnj}' falhou na validação matemática do dígito verificador CNJ. "
                "Releia com máxima atenção cada dígito após 'Processo:' / 'Autos:' (especialmente 0/8, 6/8, 3/8, 5/6, 1/7)."
            ),
        )
        if _is_valid_cnj(retry.get("numero_processo", "")):
            result = retry
        elif retry.get("numero_processo"):
            result = retry

    return result

def extract_batch_with_gemini(images_bytes_list: list[bytes], api_key: str, model_name: str = "gemini-3-flash-preview") -> list[Dict[str, Any]]:
    """
    Analisa de 1 a 5 documentos em paralelo, dedicando 1 chamada exclusiva de alta precisão por documento
    (evita mistura de números entre documentos diferentes).
    """
    if not api_key:
        raise ValueError("Chave de API do Gemini não configurada. Configure em Configurações.")
    if not images_bytes_list:
        return []

    if len(images_bytes_list) == 1:
        return [extract_with_gemini(images_bytes_list[0], api_key, model_name=model_name)]

    with ThreadPoolExecutor(max_workers=min(5, len(images_bytes_list))) as executor:
        futures = [
            executor.submit(extract_with_gemini, img_bytes, api_key, model_name)
            for img_bytes in images_bytes_list
        ]
        return [f.result() for f in futures]

def prepare_image(image_input) -> bytes:
    """
    Converte base64 data URL, bytes ou PIL Image para JPEG bytes nítidos (com correção EXIF e nitidez)
    """
    if isinstance(image_input, str):
        if "base64," in image_input:
            image_input = image_input.split("base64,")[1]
        raw_bytes = base64.b64decode(image_input)
    elif isinstance(image_input, bytes):
        raw_bytes = image_input
    else:
        raise ValueError("Formato de imagem não suportado")

    # Corrige orientação EXIF (importante para fotos tiradas na vertical pelo celular)
    img = Image.open(io.BytesIO(raw_bytes))
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    
    # Preserva resolução alta (até 2200px) e aplica leve nitidez para dígitos pequenos e manuscritos
    max_dim = 2200
    if max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

    img = ImageEnhance.Sharpness(img).enhance(1.25)

    output = io.BytesIO()
    img.save(output, format="JPEG", quality=92, optimize=True)
    return output.getvalue()
