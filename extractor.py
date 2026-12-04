import os
import json
import base64
import re
from typing import Dict, Any, Optional
from PIL import Image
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

def extract_with_gemini(image_bytes: bytes, api_key: str, model_name: str = "gemini-3-flash-preview") -> Dict[str, Any]:
    """
    Analisa 1 imagem utilizando a biblioteca oficial google-genai com baixa latência
    """
    results = extract_batch_with_gemini([image_bytes], api_key, model_name=model_name)
    return results[0]

def extract_batch_with_gemini(images_bytes_list: list[bytes], api_key: str, model_name: str = "gemini-3-flash-preview") -> list[Dict[str, Any]]:
    """
    Analisa de 1 a 5 documentos em UMA ÚNICA chamada à API Gemini (muito mais rápido).
    """
    if not api_key:
        raise ValueError("Chave de API do Gemini não configurada. Configure em Configurações.")
    if not images_bytes_list:
        return []

    # Modelos mais rápidos e estáveis primeiro (gemini-3-flash-preview ~2.4s, gemini-3.1-flash-lite ~4.1s)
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
    count = len(images_bytes_list)

    contents: list[Any] = []
    if count == 1:
        contents.append(types.Part.from_bytes(data=images_bytes_list[0], mime_type="image/jpeg"))
        contents.append(
            "Transcreva dígito por dígito em JSON estrito na ordem: "
            "1. data_recebimento (carimbo 'RECEBIDO EM', formato DD/MM/AAAA); "
            "2. numero_processo (logo após 'Processo:', 'Processo nº:', 'Autos:' ou 'Autos nº:', em maiúsculas ou minúsculas, padrão CNJ NNNNNNN-DD.AAAA.J.TR.OOOO); "
            "3. processo_sei (anotado na página, inclusive na vertical, formato .../XXXX-XX)."
        )
    else:
        for idx, img_bytes in enumerate(images_bytes_list, start=1):
            contents.append(f"Documento {idx}:")
            contents.append(types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"))
        contents.append(
            f"Analise os {count} documentos acima e transcreva dígito por dígito, retornando APENAS um JSON array com exatamente {count} objetos na mesma ordem, "
            "cada objeto contendo as 3 chaves: "
            "\"data_recebimento\" (carimbo 'RECEBIDO EM', DD/MM/AAAA), "
            "\"numero_processo\" (logo após 'Processo:', 'Processo nº:', 'Autos:' ou 'Autos nº:', em maiúsculas ou minúsculas, padrão CNJ), "
            "\"processo_sei\" (anotado na página, inclusive na vertical, formato .../XXXX-XX)."
        )

    last_error = None
    for candidate in candidate_models:
        try:
            config_kwargs: Dict[str, Any] = {
                "system_instruction": SYSTEM_INSTRUCTION,
                "response_mime_type": "application/json",
                "temperature": 0.0,
            }
            if candidate.startswith("gemini-3"):
                config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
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
            if count == 1:
                if isinstance(parsed, list):
                    parsed = parsed[0] if parsed else {}
                return [_normalize_extracted_dict(parsed)]

            if not isinstance(parsed, list):
                parsed = [parsed]
            normalized = [_normalize_extracted_dict(parsed[i] if i < len(parsed) else {}) for i in range(count)]
            return normalized

        except Exception as e:
            last_error = e
            print(f"[Aviso] Modelo {candidate} falhou, tentando próximo fallback: {e}")

    raise RuntimeError(f"Erro ao analisar com Gemini: {str(last_error)}")

def prepare_image(image_input) -> bytes:
    """
    Converte base64 data URL, bytes ou PIL Image para JPEG bytes otimizados (rápido para envio e IA)
    """
    if isinstance(image_input, str):
        if "base64," in image_input:
            image_input = image_input.split("base64,")[1]
        raw_bytes = base64.b64decode(image_input)
    elif isinstance(image_input, bytes):
        raw_bytes = image_input
    else:
        raise ValueError("Formato de imagem não suportado")

    # Otimiza e padroniza para JPEG com Pillow
    img = Image.open(io.BytesIO(raw_bytes))
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    
    # Redimensiona para até 1600px com qualidade 88 para manter dígitos pequenos bem nítidos
    max_dim = 1600
    if max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

    output = io.BytesIO()
    img.save(output, format="JPEG", quality=88, optimize=True)
    return output.getvalue()
