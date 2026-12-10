from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import time
from collections import OrderedDict
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx2

from trekking_mcp.config import Config
from trekking_mcp.constants import ESCLUSIONE_ENDPOINT_S, RETRY_AFTER_MAX_S
from trekking_mcp.errors import FonteNonDisponibile
from trekking_mcp.metriche import Metriche

log = logging.getLogger(__name__)

_RIFAI = object()


def secondi_retry_after(risposta: httpx2.Response) -> float | None:
    """Parse di `Retry-After` in secondi (numerico o HTTP-date)."""
    grezzo = risposta.headers.get("Retry-After")
    if grezzo is None:
        return None
    testo = grezzo.strip()
    try:
        return max(0.0, float(testo))
    except ValueError:
        pass
    try:
        quando = parsedate_to_datetime(testo)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if quando.tzinfo is None:
        quando = quando.replace(tzinfo=UTC)
    return max(0.0, (quando - datetime.now(UTC)).total_seconds())


def ritardo_retry(tentativo: int, retry_after: float | None = None) -> float:
    """Backoff con jitter; se c'è Retry-After, lo rispetta (più jitter piccolo)."""
    if retry_after is not None:
        return retry_after + random.uniform(0, 1)
    base = float(2**tentativo)
    return base + random.uniform(0, base)


class CacheTTL:
    """LRU con scadenza, con un tetto sia alle voci sia ai byte.

    Volutamente minimale: nessuna dipendenza esterna, e un'interfaccia piccola
    perche' chi volesse Redis sostituisce la classe, non i chiamanti.
    """

    def __init__(self, max_entry: int = 512, max_byte: int = 64 * 1024 * 1024) -> None:
        self._dati: OrderedDict[str, tuple[float, Any, int]] = OrderedDict()
        self._max = max_entry
        self._max_byte = max_byte
        self._byte = 0
        self._lock = asyncio.Lock()

    @staticmethod
    def chiave(*parti: Any) -> str:
        grezzo = json.dumps(parti, sort_keys=True, default=str)
        return hashlib.sha256(grezzo.encode()).hexdigest()[:32]

    @property
    def byte(self) -> int:
        """Peso stimato di quanto c'e' in cache, per le metriche e per i test."""
        return self._byte

    async def get(self, chiave: str) -> Any | None:
        async with self._lock:
            voce = self._dati.get(chiave)
            if voce is None:
                return None
            scadenza, valore, _ = voce
            if time.monotonic() > scadenza:
                self._scarta(chiave)
                return None
            self._dati.move_to_end(chiave)
            return valore

    async def set(self, chiave: str, valore: Any, ttl_s: int, *, peso: int = 0) -> None:
        async with self._lock:
            if chiave in self._dati:
                self._scarta(chiave)
            if peso > self._max_byte:
                log.debug("risposta da %d byte oltre il tetto di cache: non memorizzata", peso)
                return
            self._dati[chiave] = (time.monotonic() + ttl_s, valore, peso)
            self._byte += peso
            while self._dati and (len(self._dati) > self._max or self._byte > self._max_byte):
                self._scarta(next(iter(self._dati)))

    def _scarta(self, chiave: str) -> None:
        """Rimuove una voce tenendo aggiornato il totale. Chiamare sotto lock."""
        _, _, peso = self._dati.pop(chiave)
        self._byte -= peso

    async def svuota(self) -> None:
        async with self._lock:
            self._dati.clear()
            self._byte = 0


class ClientHttp:
    """Wrapper su httpx2 con retry esponenziale, cache e coalescing."""

    def __init__(self, config: Config, metriche: Metriche, cache: CacheTTL | None = None) -> None:
        self._client: httpx2.AsyncClient | None = None
        self.config = config
        self.metriche = metriche
        self.cache = cache or CacheTTL(config.cache_max_entry, config.cache_max_byte)
        self._in_volo: dict[str, asyncio.Future[Any]] = {}
        self._coalescing = asyncio.Lock()
        self._avvio = asyncio.Lock()
        self._esclusi: dict[str, float] = {}
        """URL che hanno appena fallito -> istante (monotonic) fino a cui stanno in fondo alla fila."""

    async def avvia(self) -> None:
        async with self._avvio:
            if self._client is None:
                self._client = httpx2.AsyncClient(
                    timeout=self.config.timeout_s,
                    headers={"User-Agent": self.config.user_agent, "Accept-Encoding": "gzip"},
                    follow_redirects=True,
                )

    async def chiudi(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def json(
        self,
        metodo: str,
        url: str,
        *,
        fonte: str,
        ttl_s: int | None = None,
        max_retry: int | None = None,
        guardia: AbstractAsyncContextManager[Any] | None = None,
        riserve: Sequence[str] = (),
        **kwargs: Any,
    ) -> Any:
        """Esegue una richiesta e restituisce JSON, con cache e retry.

        Solleva `FonteNonDisponibile` (mai un'eccezione httpx2 grezza) cosi' il
        layer dei tool ha un solo tipo di errore da tradurre per il client.

        `guardia` (un semaforo, un limitatore di frequenza) avvolge solo i
        tentativi che vanno davvero in rete: un cache hit o un'attesa in
        coalescing non la toccano, e le pause di backoff fra un tentativo e
        l'altro la lasciano libera per gli altri chiamanti.

        `riserve` sono URL alternativi che servono la stessa API (mirror). Su un
        errore ritentabile si passa subito al successivo, senza backoff; la
        chiave di cache resta quella di `url`, qualunque server abbia risposto.
        """
        if self._client is None:
            await self.avvia()
        assert self._client is not None

        usa_cache = ttl_s is not None and metodo.upper() in {"GET", "POST"}
        chiave = CacheTTL.chiave(metodo, url, kwargs.get("params"), kwargs.get("data"), kwargs.get("json"))

        if not usa_cache:
            return await self._richiedi(
                metodo,
                url,
                fonte=fonte,
                ttl_s=None,
                chiave=chiave,
                max_retry=max_retry,
                guardia=guardia,
                riserve=riserve,
                **kwargs,
            )

        while True:
            if (cachato := await self.cache.get(chiave)) is not None:
                self.metriche.cache_hit(fonte)
                log.debug("cache hit %s %s", fonte, url)
                return cachato

            async with self._coalescing:
                if (cachato := await self.cache.get(chiave)) is not None:
                    self.metriche.cache_hit(fonte)
                    log.debug("cache hit %s %s", fonte, url)
                    return cachato

                if (in_volo := self._in_volo.get(chiave)) is not None:
                    capofila: asyncio.Future[Any] | None = None
                    da_attendere: asyncio.Future[Any] | None = in_volo
                else:
                    capofila = asyncio.get_running_loop().create_future()
                    self._in_volo[chiave] = capofila
                    da_attendere = None
                    self.metriche.cache_miss(fonte)

            if da_attendere is not None:
                log.debug("coalescing %s %s", fonte, url)
                risultato = await self._attendi(da_attendere)
                if risultato is not _RIFAI:
                    self.metriche.coalescing(fonte)
                    return risultato
                continue

            assert capofila is not None
            return await self._guida(
                capofila,
                metodo,
                url,
                fonte=fonte,
                ttl_s=ttl_s,
                chiave=chiave,
                max_retry=max_retry,
                guardia=guardia,
                riserve=riserve,
                **kwargs,
            )

    async def _attendi(self, in_volo: asyncio.Future[Any]) -> Any:
        """Attende la richiesta identica gia' in corso."""
        await asyncio.wait([in_volo])
        if in_volo.cancelled():
            return _RIFAI
        return in_volo.result()

    async def _guida(
        self,
        attesa: asyncio.Future[Any],
        metodo: str,
        url: str,
        *,
        fonte: str,
        ttl_s: int | None,
        chiave: str,
        max_retry: int | None,
        guardia: AbstractAsyncContextManager[Any] | None = None,
        riserve: Sequence[str] = (),
        **kwargs: Any,
    ) -> Any:
        """Fa la richiesta come capofila, pubblicando l'esito a chi si accoda.

        `attesa` e' gia' in `_in_volo` (registrata sotto `_coalescing`). Il pop
        e' leader-aware: rimuove solo se la voce punta ancora a questo Future,
        cosi' un capofila in ritardo non cancella la ripresa di un altro.
        """
        try:
            dati = await self._richiedi(
                metodo,
                url,
                fonte=fonte,
                ttl_s=ttl_s,
                chiave=chiave,
                max_retry=max_retry,
                guardia=guardia,
                riserve=riserve,
                **kwargs,
            )
        except asyncio.CancelledError:
            attesa.cancel()
            raise
        except BaseException as exc:
            attesa.set_exception(exc)
            attesa.exception()
            raise
        else:
            attesa.set_result(dati)
            return dati
        finally:
            async with self._coalescing:
                if self._in_volo.get(chiave) is attesa:
                    self._in_volo.pop(chiave, None)

    def _ordine_endpoint(self, url: str, riserve: Sequence[str]) -> list[str]:
        """Server da provare: prima quelli sani nell'ordine dato, poi quelli esclusi.

        Un server escluso non viene scartato: se falliscono tutti, si riprova
        anche lui piuttosto che arrendersi senza tentare.
        """
        candidati = list(dict.fromkeys([url, *riserve]))
        adesso = time.monotonic()
        return sorted(candidati, key=lambda u: self._esclusi.get(u, 0.0) > adesso)

    def _escludi(self, url: str, secondi: float) -> None:
        self._esclusi[url] = time.monotonic() + secondi

    async def _richiedi(
        self,
        metodo: str,
        url: str,
        *,
        fonte: str,
        ttl_s: int | None,
        chiave: str,
        max_retry: int | None,
        guardia: AbstractAsyncContextManager[Any] | None = None,
        riserve: Sequence[str] = (),
        **kwargs: Any,
    ) -> Any:
        """Una richiesta con i suoi retry. Non consulta la cache: la popola.

        Con un solo server: `max_retry` tentativi con backoff, come sempre.
        Con delle riserve: i tentativi sono almeno tanti quanti i server; dopo un
        errore si passa al server successivo senza attendere, e il backoff si
        paga solo quando si torna al primo della lista. Il server che ha fallito
        resta in fondo alla fila per `ESCLUSIONE_ENDPOINT_S` (o per quanto chiede
        il suo `Retry-After`), cosi' le richieste successive non ripagano il suo
        timeout.
        """
        assert self._client is not None

        endpoint = self._ordine_endpoint(url, riserve)
        multipli = len(endpoint) > 1
        ultimo_errore: Exception | None = None
        grezzo = self.config.max_retry if max_retry is None else max_retry
        tentativi = max(1, grezzo, len(endpoint))
        for tentativo in range(tentativi):
            corrente = endpoint[tentativo % len(endpoint)]
            try:
                async with guardia if guardia is not None else nullcontext():
                    avvio = time.perf_counter()
                    risposta = await self._client.request(metodo, corrente, **kwargs)
                self.metriche.chiamata(fonte, (time.perf_counter() - avvio) * 1000)
                self.metriche.stato_http(fonte, risposta.status_code)
                if risposta.status_code in (429, 502, 503, 504):
                    raise httpx2.HTTPStatusError(
                        f"HTTP {risposta.status_code}", request=risposta.request, response=risposta
                    )
                if 400 <= risposta.status_code < 500:
                    # Un 400 e' la richiesta a essere sbagliata: un altro server
                    # risponderebbe uguale. Gli altri 4xx (403, 408...) possono
                    # dipendere dal singolo server, e con delle riserve si prova oltre.
                    if not multipli or risposta.status_code == 400:
                        self.metriche.errore(fonte)
                        raise FonteNonDisponibile(
                            fonte=fonte, dettaglio=f"HTTP {risposta.status_code} (errore definitivo)"
                        )
                    raise httpx2.HTTPStatusError(
                        f"HTTP {risposta.status_code}", request=risposta.request, response=risposta
                    )
                risposta.raise_for_status()
                dati = risposta.json()
                self._esclusi.pop(corrente, None)
                if ttl_s is not None:
                    await self.cache.set(chiave, dati, ttl_s, peso=len(risposta.content))
                return dati
            except (httpx2.HTTPError, ValueError) as exc:
                ultimo_errore = exc
                retry_after = None
                if isinstance(exc, httpx2.HTTPStatusError) and exc.response is not None:
                    retry_after = secondi_retry_after(exc.response)

                ultimo = tentativo == tentativi - 1
                if multipli:
                    self._escludi(corrente, max(ESCLUSIONE_ENDPOINT_S, retry_after or 0.0))

                if retry_after is not None and retry_after > RETRY_AFTER_MAX_S and (not multipli or ultimo):
                    self.metriche.errore(fonte)
                    raise FonteNonDisponibile(
                        fonte=fonte,
                        dettaglio=f"la fonte chiede di attendere {retry_after:.0f}s, oltre il tetto di "
                        f"{RETRY_AFTER_MAX_S:.0f}s: non resto in attesa",
                    ) from exc

                if ultimo:
                    break

                prossimo = endpoint[(tentativo + 1) % len(endpoint)]
                if prossimo != corrente and (tentativo + 1) % len(endpoint) != 0:
                    self.metriche.failover(fonte)
                    log.warning("%s: %s fallito (%s), passo a %s", fonte, corrente, exc, prossimo)
                    continue

                giro = tentativo // len(endpoint)
                breve = retry_after if retry_after is not None and retry_after <= RETRY_AFTER_MAX_S else None
                attesa = ritardo_retry(giro, breve)
                self.metriche.retry(fonte)
                log.warning(
                    "%s: tentativo %d fallito (%s), riprovo tra %.1fs",
                    fonte,
                    tentativo + 1,
                    exc,
                    attesa,
                )
                await asyncio.sleep(attesa)

        self.metriche.errore(fonte)
        raise FonteNonDisponibile(fonte=fonte, dettaglio=str(ultimo_errore)) from ultimo_errore
