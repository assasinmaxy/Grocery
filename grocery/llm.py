"""OpenAI-compatible LLM client (chat/completions) used in a few narrow points."""
from __future__ import annotations
import json, os, re, time, urllib.request, urllib.error
from typing import List, Dict, Any, Optional


from .audit_log import AuditLogger


class LLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(self, base_url: Optional[str] = None, api_key: Optional[str] = None,
                 model: Optional[str] = None, timeout: float = 60.0,
                 audit: Optional[AuditLogger] = None):
        self.base_url = (base_url or os.environ.get("LLM_BASE_URL") or "https://api.teamorouter.com/v1").rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("LLM_API_KEY", "")
        self.model = model or os.environ.get("LLM_MODEL") or "deepseek-flash-1214"
        self.timeout = timeout
        self.audit = audit or AuditLogger()

    # ---------- low level ----------
    def chat(self, messages: List[Dict[str, str]], temperature: float = 0.0,
             max_tokens: int = 32768, response_format: dict | None = None,
             retries: int = 2, retry_delay: float = 2.0) -> str:
        """Call the LLM; retry twice on network/HTTP/empty-answer failures."""
        if not self.api_key:
            raise LLMError("LLM_API_KEY is not set")
        payload = {"model": self.model, "messages": messages, "temperature": temperature,
                   "max_tokens": max_tokens}
        if response_format:
            payload["response_format"] = response_format
        attempts = max(0, int(retries)) + 1
        last_err: Optional[Exception] = None
        for attempt in range(1, attempts + 1):
            req = urllib.request.Request(
                self.base_url + "/chat/completions",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    data = json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="ignore")
                if self.audit:
                    self.audit.log("llm_error", {"model": self.model, "messages": messages,
                                                 "error": f"HTTP {e.code}: {body[:500]}", "attempt": attempt})
                last_err = LLMError(f"HTTP {e.code}: {body[:300]}")
                # 4xx (except 429) is a client error -> no point retrying
                if 400 <= e.code < 500 and e.code != 429:
                    raise last_err from e
            except Exception as e:
                if self.audit:
                    self.audit.log("llm_error", {"model": self.model, "messages": messages,
                                                 "error": str(e), "attempt": attempt})
                last_err = LLMError(str(e))
            else:
                try:
                    content = data["choices"][0]["message"]["content"]
                    finish = data["choices"][0].get("finish_reason")
                    if content is None or (isinstance(content, str) and not content.strip()):
                        raise LLMError("empty response")
                    if self.audit:
                        self.audit.log("llm_call", {
                            "model": self.model,
                            "max_tokens": max_tokens,
                            "finish_reason": finish,
                            "messages": messages,
                            "response": content,
                            "usage": data.get("usage"),
                        })
                    return content
                except Exception as e:
                    if self.audit:
                        self.audit.log("llm_error", {"model": self.model, "messages": messages,
                                                     "error": f"unexpected: {str(data)[:500]}", "attempt": attempt})
                    last_err = LLMError(f"unexpected response: {str(data)[:300]}")
            if attempt < attempts:
                try:
                    time.sleep(retry_delay)
                except Exception:
                    pass
        raise last_err or LLMError("LLM request failed")

    @staticmethod
    def _json(text: str):
        """Extract a JSON object/array from an LLM answer (handles ```json fences & wrappers)."""
        s = (text or "").strip()
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
        try:
            return json.loads(s)
        except Exception:
            pass
        # Try regex extraction of JSON array or object
        for pat in (r"(\[[\s\S]*\])", r"(\{[\s\S]*\})"):
            m = re.search(pat, s)
            if m:
                try:
                    return json.loads(m.group(1))
                except Exception:
                    pass
        for ch in ("{", "["):
            i = s.find(ch)
            if i != -1:
                for j in range(len(s), i, -1):
                    try:
                        return json.loads(s[i:j])
                    except Exception:
                        continue
        raise LLMError(f"LLM did not return valid JSON: {s[:200]}")

    # ---------- 1) batch parse wishes ----------
    def parse_wishes(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        sys = ("Ты разбираешь сообщения из семейного чата в структурированные заявки на продукты. "
               "Одно сообщение — обычно один продукт (может быть несколько через запятую — тогда "
               "НЕСКОЛЬКО заявок из одного сообщения). Верни строго JSON-массив объектов со схемой: "
               "[{name, qty, unit, weight, weight_unit, brand, fat, max_price, source_message_id}]. "
               "Поля, которых нет, — null. Числа — числами. Не выдумывай. "
               "Никаких пояснений вне JSON.")
        item = {"messages": messages}
        raw = self.chat([{"role": "system", "content": sys},
                         {"role": "user", "content": json.dumps(item, ensure_ascii=False)}])
        data = self._json(raw)
        if not isinstance(data, list):
            raise LLMError("parse_wishes: expected array")
        return data

    # ---------- 2) choose ambiguous candidate ----------
    def choose_candidate(self, wish: str, candidates: List[Dict[str, Any]]) -> Optional[int]:
        sys = ("Выбери из кандидатов товар, наиболее подходящий запросу пользователя. "
               "Учитывай название, бренд, жирность, вес/фасовку, цену и рейтинг. "
               "Верни JSON: {\"index\": число} (0-базовый индекс) или {\"index\": null}, если не уверен.")
        raw = self.chat([{"role": "system", "content": sys},
                         {"role": "user", "content": json.dumps({"wish": wish, "candidates": candidates}, ensure_ascii=False)}])
        d = self._json(raw)
        i = d.get("index")
        if isinstance(i, int) and 0 <= i < len(candidates):
            return i
        return None

    # ---------- 3) check cart before publication ----------
    def check_cart(self, wishes: List[str], items: List[Dict[str, Any]]) -> List[str]:
        sys = ("Проверь, какие позиции из списка желаний ОТСУТСТВУЮТ в собранной корзине "
               "(их нет совсем). Замены и неточности не перечисляй. "
               "Верни JSON-массив названий отсутствующих позиций по-русски (коротко, только название). "
               "Если всё в порядке — [].")
        raw = self.chat([{"role": "system", "content": sys},
                         {"role": "user", "content": json.dumps({"wishes": wishes, "cart": items}, ensure_ascii=False)}])
        data = self._json(raw)
        return [str(x) for x in data] if isinstance(data, list) else []

    # ---------- 4) clarify/classify message after cart ----------
    def classify_followup(self, text: str, has_cart: bool, product_names: List[str]) -> Dict[str, Any]:
        sys = ("После публикации корзины пользователь пишет сообщение. Классифицируй намерение. "
               "Варианты intent: 'new_list' (новый список продуктов), 'add' (добавить в существующую "
               "корзину), 'refine' (заменить/убрать/изменить количество), 'question' (вопрос). "
               "Верни JSON: {\"intent\": ..., \"products\": [имена продуктов, которые он хочет "
               "добавить/изменить], \"note\": краткое пояснение}.")
        raw = self.chat([{"role": "system", "content": sys},
                         {"role": "user", "content": json.dumps(
                             {"text": text, "has_cart": has_cart, "products": product_names}, ensure_ascii=False)}])
        d = self._json(raw)
        if not isinstance(d, dict):
            raise LLMError("classify_followup: expected object")
        return d

    # ---------- 5) classify question importance ----------
    def classify_question(self, question: str) -> str:
        sys = ("Оцени важность уточняющего вопроса для закупки продуктов: 'all' (вкусовой, можно "
               "решить самому), 'important' (существенно: другая жирность/бренд/аналог), "
               "'critical' (блокирует: товар кончился, сервис недоступен). Верни JSON: {\"level\": ...}.")
        raw = self.chat([{"role": "system", "content": sys},
                         {"role": "user", "content": question}])
        d = self._json(raw)
        lvl = d.get("level")
        return lvl if lvl in ("all", "important", "critical") else "important"

    # ---------- 6) batch query expansion (fresh context, 1 call per cart build) ----------
    def expand_queries(self, wishes: List[str]) -> List[str]:
        """Expand short user wishes into clear store search queries in ONE LLM call.

        Fresh context: no prior conversation history is sent.
        """
        if not wishes:
            return []
        sys = (
            "Ты — помощник по поиску продуктов в онлайн-магазинах (ВкусВилл, Лента).\n"
            "Задача: за один запрос преобразовать каждую короткую просьбу пользователя в "
            "точный поисковый запрос для каталога магазина (по-русски, 2–6 слов, существительное "
            "на первом месте, без лишних предлогов и оценочных слов вроде 'недорогой', 'вкусный').\n"
            "Правила:\n"
            "1. Ставь главный продукт первым словом: 'яблоки' -> 'яблоки свежие', "
            "'куриные ножки на косточке 2 кг' -> 'голень куриная', "
            "'очень острый соус недорогой' -> 'соус острый чили', "
            "'виноград без косточек' -> 'виноград кишмиш без косточек', "
            "'сыр моцарелла в рассоле кусочками' -> 'сыр моцарелла в рассоле мини', "
            "'молоко 10 пачек северная долина' -> 'молоко северная долина', "
            "'лук замороженный' -> 'лук репчатый замороженный'.\n"
            "2. Сохраняй бренд, сорт, жирность и форму, если они указаны.\n"
            "3. Убирай количество/цену ('10 пачек', '3 кг', 'до 200 руб', 'недорогой').\n"
            "4. Не добавляй категории, которых нет в магазине, и не выдумывай бренды.\n"
            "5. ДЛЯ ЗАМОРОЖЕННЫХ овощей/ягод пиши короткий запрос со словом 'замороженный' или "
            "'быстрозамороженный' (напр. 'лук репчатый быстрозамороженный'), НЕ заменяй их на "
            "сушёные специи или лепёшки.\n"
            "Верни СТРОГО JSON-массив строк той же длины и в том же порядке, что и входной список. "
            "Никаких пояснений вне JSON."
        )
        raw = self.chat([
            {"role": "system", "content": sys},
            {"role": "user", "content": json.dumps({"wishes": wishes}, ensure_ascii=False)},
        ], max_tokens=32768)
        data = self._json(raw)
        if isinstance(data, dict):
            for k in ("queries", "items", "result", "wishes"):
                if isinstance(data.get(k), list):
                    data = data[k]
                    break
        if not isinstance(data, list) or len(data) != len(wishes):
            raise LLMError(f"expand_queries: expected array of len {len(wishes)}, got {type(data).__name__}")
        return [str(x).strip() or wishes[i] for i, x in enumerate(data)]

    # ---------- 7) iterative post-build cart review (fresh context) ----------
    def review_cart(self, wishes: List[str], cart: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Verify that every item in the assembled cart matches what the user requested.

        Fresh context: no prior conversation history is sent.
        Returns: {"ok": bool, "replacements": [{"index": int (1-based), "query": str, "reason": str}]}
        """
        if not cart:
            return {"ok": True, "replacements": []}
        sys = (
            "Ты — строгий контролёр качества продуктовой корзины (ВкусВилл, Лента).\n"
            "Тебе даны: список пожеланий пользователя и фактически собранная корзина "
            "(с 1-базовыми номерами позиций index).\n"
            "Задача: проверить каждую позицию — действительно ли товар в корзине является тем, "
            "что просил пользователь.\n"
            "Что считать ОШИБКОЙ (требуется замена):\n"
            "- другой тип товара (напр. 'сок с печеньем' вместо 'печенье', 'приправа для картофеля' "
            "вместо 'картофель', 'лимонад мандарин' вместо 'мандарины', 'корм для кошек' вместо 'соус', "
            "'бальзам для волос' вместо 'острый соус', 'лепёшка с луком' вместо 'лук замороженный', "
            "'яйцо куриное' вместо 'куриные ножки', 'машинное масло' вместо 'сливочное масло');\n"
            "- консервы/сироп вместо свежих фруктов/овощей (напр. 'мандарины в сиропе' вместо 'мандарины');\n"
            "- перепелиное яйцо вместо обычного 'яйцо' (если не просили перепелиное);\n"
            "- сосиски вместо 'сардельки', другой бренд когда бренд указан явно (если его реально можно найти);\n"
            "- если пользователь просит очень острый соус, то 'сладкий чили' НЕ подходит — переформулируй "
            "так, чтобы найти перечный/табаско/жгучий/хабанеро соус;\n"
            "- при повторной проверке НИКОГДА не повторяй один и тот же query, если он уже не дал "
            "другого товара — используй синоним (напр. 'табаско красный' вместо 'соус острый чили', "
            "'виноград без косточек' вместо 'виноград кишмиш', 'лук репчатый быстрозамороженный' вместо 'лук замороженный').\n"
            "- НЕ предлагай сушёный лук/специи/вареники/лепёшки вместо замороженного лука.\n"
            "Что НЕ считать ошибкой:\n"
            "- обычное отличие веса/фасовки/жирности (если пользователь не указал конкретную);\n"
            "- синонимичные названия одного продукта (напр. 'голень куриная' для 'куриные ножки на косточке', "
            "'пельмени Бульмени' для 'Бульмени').\n"
            "Формат ответа — СТРОГО JSON:\n"
            "Если всё в порядке: {\"ok\": true, \"replacements\": []}\n"
            "Если есть ошибки: {\"ok\": false, \"replacements\": [{\"index\": <1-based номер>, "
            "\"query\": \"<новый точный поисковый запрос для каталога магазина, 2-5 слов>\", "
            "\"reason\": \"<кратко почему>\"}]}.\n"
            "Никаких пояснений вне JSON."
        )
        raw = self.chat([
            {"role": "system", "content": sys},
            {"role": "user", "content": json.dumps({"wishes": wishes, "cart": cart}, ensure_ascii=False)},
        ], max_tokens=32768)
        d = self._json(raw)
        if not isinstance(d, dict):
            raise LLMError("review_cart: expected object")
        ok = bool(d.get("ok"))
        repls = d.get("replacements") or []
        if not isinstance(repls, list):
            repls = []
        clean_repls = []
        for r in repls:
            if not isinstance(r, dict):
                continue
            idx = r.get("index")
            q = str(r.get("query") or "").strip()
            if isinstance(idx, int) and idx >= 1 and q:
                clean_repls.append({
                    "index": idx,
                    "query": q,
                    "reason": str(r.get("reason") or "").strip(),
                })
        if clean_repls:
            ok = False
        return {"ok": ok, "replacements": clean_repls}

    # ---------- 8) batch candidate selection from top-N per store with match_pct ----------
    def choose_candidates_batch(self, items: List[Dict[str, Any]]) -> Dict[str, Optional[Dict[str, Any]]]:
        """Choose the best matching candidate index and confidence percentage (0..100) for each wish.

        Each entry in ``items``: {"key": str, "wish": str, "store": str, "candidates": [{"name", "price"}]}.
        Returns {key: {"index": int|None, "match_pct": int, "reason": str}}.
        """
        if not items:
            return {}
        sys = (
            "Ты — эксперт по подбору продуктов в онлайн-магазинах (ВкусВилл, Лента).\n"
            "Для каждой позиции дан запрос пользователя (wish) и список кандидатов из магазина "
            "(candidates, индексация с 0).\n"
            "Оцени, какой кандидат лучше всего соответствует смыслу запроса, и укажи "
            "процент совпадения match_pct (0..100):\n"
            "- 90..100: именно тот товар, что просил пользователь (совпадает тип, бренд, состояние);\n"
            "- 60..89: тот же тип товара, но мелкое отличие (фасовка/жирность/близкий бренд);\n"
            "- 1..59: слабая замена / компромисс (невыполнено важное условие: нет бренда, не острый и т. п.);\n"
            "- 0 (index=null): другой продукт, категорически НЕ подходит (например, масло вместо молока, "
            "свежий лук вместо замороженного, сладкий сок вместо печенья, другие пельмени вместо 'Бульмени').\n"
            "Поле reason не нужно — только index и match_pct.\n"
            "Верни СТРОГО JSON-объект вида:\n"
            "{\"<key>\": {\"index\": <0-based int или null>, \"match_pct\": <0..100>}, ...}.\n"
            "Никаких пояснений вне JSON."
        )
        compact = [
            {
                "key": it["key"],
                "wish": it["wish"],
                "candidates": [{"i": idx, "name": c.get("name")} for idx, c in enumerate(it.get("candidates") or [])],
            }
            for it in items
        ]
        raw = self.chat([
            {"role": "system", "content": sys},
            {"role": "user", "content": json.dumps({"items": compact}, ensure_ascii=False)},
        ], max_tokens=32768)
        d = self._json(raw)
        if not isinstance(d, dict):
            raise LLMError("choose_candidates_batch: expected object")
        out: Dict[str, Optional[Dict[str, Any]]] = {}
        by_key = {it["key"]: len(it.get("candidates") or []) for it in items}
        for k, v in d.items():
            if k not in by_key:
                continue
            n = by_key[k]
            if isinstance(v, dict):
                idx = v.get("index")
                try:
                    pct = max(0, min(100, int(v.get("match_pct", 0))))
                except Exception:
                    pct = 0
                reason = str(v.get("reason") or "").strip()
                if isinstance(idx, int) and 0 <= idx < n and pct > 0:
                    out[k] = {"index": idx, "match_pct": pct, "reason": reason}
                else:
                    out[k] = {"index": None, "match_pct": 0, "reason": reason}
            elif isinstance(v, int) and 0 <= v < n:
                out[k] = {"index": v, "match_pct": 80, "reason": ""}
            else:
                out[k] = {"index": None, "match_pct": 0, "reason": ""}
        return out
