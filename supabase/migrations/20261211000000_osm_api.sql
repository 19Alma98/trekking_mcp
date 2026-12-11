-- API in sola lettura sui dati OSM (sentieri, ricoveri, luoghi) per trekking-mcp.
--
-- Le tabelle stanno nello schema `osm`, che NON e' esposto da PostgREST: le crea
-- e le sostituisce ogni giorno `scripts/carica_osm.py` (carica in `osm_nuovo`,
-- poi scambia gli schemi in una transazione). Qui ci sono solo l'estensione e
-- le funzioni RPC in `public`, l'unica cosa che il client anonimo puo' chiamare.
--
-- Le funzioni restituiscono JSON con la stessa forma delle risposte Overpass
-- (`{"elements": [...]}`, `out tags center` / `out tags geom`): il server MCP
-- riusa cosi' gli stessi convertitori di `sources/overpass.py`.
--
-- I corpi sono stringhe (non `BEGIN ATOMIC`): i nomi `osm.*` si risolvono a ogni
-- esecuzione, quindi le funzioni seguono lo scambio di schema senza essere
-- ricreate. `check_function_bodies = off` permette di crearle prima del primo
-- caricamento, quando lo schema `osm` non esiste ancora.
--
-- Dati (c) contributori OpenStreetMap, licenza ODbL.

set check_function_bodies = off;

create extension if not exists postgis with schema extensions;

-- Su Supabase e' gia' cosi'; esplicito perche' le funzioni usano PostGIS dallo
-- schema `extensions` con i privilegi di chi le chiama (security invoker).
grant usage on schema extensions to anon, authenticated;

-- Un nodo o una way puntiforme come elemento Overpass con `out tags center`.
create or replace function public.osm_elemento_punto(
    osm_tipo char(1), osm_id bigint, geom extensions.geometry, tags jsonb
)
returns jsonb
language sql
immutable
parallel safe
set search_path = extensions, pg_catalog
as $$
    select case
        when osm_tipo = 'n' then
            jsonb_build_object('type', 'node', 'id', osm_id, 'lat', ST_Y(geom), 'lon', ST_X(geom), 'tags', tags)
        else
            jsonb_build_object(
                'type', 'way', 'id', osm_id, 'tags', tags,
                'center', jsonb_build_object('lat', ST_Y(geom), 'lon', ST_X(geom))
            )
    end
$$;

-- Equivalente di `query_sentieri`: relation route=hiking il cui tracciato tocca
-- il riquadro, con i filtri opzionali su ref, ente e testo. Ordinate per
-- distanza dal centro del riquadro, cosi' il tetto `limite` tiene le piu' vicine.
create or replace function public.osm_cerca_sentieri(
    sud double precision,
    ovest double precision,
    nord double precision,
    est double precision,
    ref text default null,
    operatore text default null,
    testo text default null,
    limite integer default 2000
)
returns jsonb
language sql
stable
parallel safe
set search_path = extensions, pg_catalog
as $$
    with riquadro as (
        select ST_MakeEnvelope(ovest, sud, est, nord, 4326) as g
    ),
    filtri as (
        select
            nullif(btrim(osm_cerca_sentieri.ref), '') as ref,
            nullif(btrim(operatore), '') as operatore,
            -- Testo libero cercato come sottostringa letterale: si neutralizzano
            -- i caratteri speciali di LIKE, come `re.escape` per Overpass.
            '%' || replace(replace(replace(nullif(btrim(testo), ''), '\', '\\'), '%', '\%'), '_', '\_') || '%'
                as testo_like,
            '%' || replace(replace(replace(nullif(btrim(operatore), ''), '\', '\\'), '%', '\%'), '_', '\_') || '%'
                as operatore_like
    ),
    trovati as (
        select s.osm_id, s.tags, s.centro
        from osm.sentieri s
        join osm.sentieri_tracciato t on t.osm_id = s.osm_id
        cross join riquadro r
        cross join filtri f
        where t.geom && r.g
          and ST_Intersects(t.geom, r.g)
          and (f.ref is null or s.tags ->> 'ref' = f.ref)
          and (
              f.operatore is null
              or case
                  when lower(f.operatore) = 'cai' then coalesce(s.tags ->> 'operator', '') ~* 'C\.?A\.?I\.?'
                  else coalesce(s.tags ->> 'operator', '') ilike f.operatore_like
              end
          )
          and (
              f.testo_like is null
              or concat_ws(' ', s.tags ->> 'name', s.tags ->> 'from', s.tags ->> 'to', s.tags ->> 'description')
                  ilike f.testo_like
          )
        order by s.centro <-> ST_Centroid(r.g)
        limit least(greatest(limite, 1), 5000)
    )
    select jsonb_build_object(
        'elements',
        coalesce(
            jsonb_agg(
                jsonb_build_object('type', 'relation', 'id', osm_id, 'tags', tags)
                || case
                    when centro is null then '{}'::jsonb
                    else jsonb_build_object('center', jsonb_build_object('lat', ST_Y(centro), 'lon', ST_X(centro)))
                end
            ),
            '[]'::jsonb
        )
    )
    from trovati
$$;

-- Equivalente di `query_ricoveri`: rifugi, bivacchi e ripari entro un raggio.
create or replace function public.osm_cerca_ricoveri(
    lat double precision,
    lon double precision,
    raggio_m integer
)
returns jsonb
language sql
stable
parallel safe
set search_path = extensions, pg_catalog
as $$
    select jsonb_build_object(
        'elements',
        coalesce(jsonb_agg(public.osm_elemento_punto(r.osm_tipo, r.osm_id, r.geom, r.tags)), '[]'::jsonb)
    )
    from osm.ricoveri r
    where ST_DWithin(
        r.geom::geography,
        ST_SetSRID(ST_MakePoint(lon, lat), 4326)::geography,
        least(greatest(raggio_m, 1), 50000)
    )
$$;

-- Equivalente di `query_luoghi_bbox`: luoghi nominabili in un riquadro.
create or replace function public.osm_luoghi_nel_riquadro(
    sud double precision,
    ovest double precision,
    nord double precision,
    est double precision,
    limite integer default 500
)
returns jsonb
language sql
stable
parallel safe
set search_path = extensions, pg_catalog
as $$
    with riquadro as (
        select ST_MakeEnvelope(ovest, sud, est, nord, 4326) as g
    ),
    trovati as (
        select l.*
        from osm.luoghi l
        cross join riquadro r
        where l.geom && r.g
        order by l.geom <-> ST_Centroid(r.g)
        limit least(greatest(limite, 1), 2000)
    )
    select jsonb_build_object(
        'elements',
        coalesce(jsonb_agg(public.osm_elemento_punto(osm_tipo, osm_id, geom, tags)), '[]'::jsonb)
    )
    from trovati
$$;

-- Equivalente di `query_relation`: un sentiero per id, con tag e centro.
create or replace function public.osm_leggi_sentiero(relation_id bigint)
returns jsonb
language sql
stable
parallel safe
set search_path = extensions, pg_catalog
as $$
    select jsonb_build_object(
        'elements',
        coalesce(
            jsonb_agg(
                jsonb_build_object('type', 'relation', 'id', s.osm_id, 'tags', s.tags)
                || case
                    when s.centro is null then '{}'::jsonb
                    else jsonb_build_object('center', jsonb_build_object('lat', ST_Y(s.centro), 'lon', ST_X(s.centro)))
                end
            ),
            '[]'::jsonb
        )
    )
    from osm.sentieri s
    where s.osm_id = relation_id
$$;

-- Equivalente di `query_geometria` (`out tags geom`): il sentiero con un membro
-- way per ogni linea del tracciato (semplificato in fase di caricamento).
create or replace function public.osm_leggi_geometria(relation_id bigint)
returns jsonb
language sql
stable
parallel safe
set search_path = extensions, pg_catalog
as $$
    select jsonb_build_object(
        'elements',
        coalesce(
            jsonb_agg(
                jsonb_build_object(
                    'type', 'relation',
                    'id', s.osm_id,
                    'tags', s.tags,
                    'members', coalesce(
                        (
                            select jsonb_agg(
                                jsonb_build_object(
                                    'type', 'way',
                                    'ref', 0,
                                    'role', '',
                                    'geometry', (
                                        select jsonb_agg(
                                            jsonb_build_object('lat', ST_Y(p.geom), 'lon', ST_X(p.geom))
                                            order by p.path
                                        )
                                        from ST_DumpPoints(d.geom) p
                                    )
                                )
                                order by d.path
                            )
                            from osm.sentieri_tracciato t
                            cross join lateral ST_Dump(t.geom) d
                            where t.osm_id = s.osm_id
                        ),
                        '[]'::jsonb
                    )
                )
                || case
                    when s.centro is null then '{}'::jsonb
                    else jsonb_build_object('center', jsonb_build_object('lat', ST_Y(s.centro), 'lon', ST_X(s.centro)))
                end
            ),
            '[]'::jsonb
        )
    )
    from osm.sentieri s
    where s.osm_id = relation_id
$$;

-- Freschezza e provenienza dei dati: data dell'estratto, data del caricamento,
-- conteggi, attribuzione. Il server la puo' riportare nei campi `fonti`.
create or replace function public.osm_info()
returns jsonb
language sql
stable
set search_path = extensions, pg_catalog
as $$
    select coalesce(jsonb_object_agg(chiave, valore), '{}'::jsonb) from osm.meta
$$;

grant execute on function
    public.osm_elemento_punto(char, bigint, extensions.geometry, jsonb),
    public.osm_cerca_sentieri(double precision, double precision, double precision, double precision, text, text, text, integer),
    public.osm_cerca_ricoveri(double precision, double precision, integer),
    public.osm_luoghi_nel_riquadro(double precision, double precision, double precision, double precision, integer),
    public.osm_leggi_sentiero(bigint),
    public.osm_leggi_geometria(bigint),
    public.osm_info()
to anon, authenticated;
