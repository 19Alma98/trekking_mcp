-- Cache profili altimetrici (schema stabile fuori dallo swap giornaliero di `osm`)
-- e arricchimento di osm_cerca_sentieri / osm_leggi_sentiero con profilo_aggregato.
--
-- La colonna osm.sentieri.lunghezza_m e' popolata dal caricatore OSM (Task 3):
-- dopo il deploy conviene un nuovo carico per lunghezza_km da geometria quando
-- la cache DEM non ha ancora una riga.

set check_function_bodies = off;

create schema if not exists osm_cache;

create table if not exists osm_cache.sentieri_profilo (
    osm_id bigint primary key,
    lunghezza_km double precision not null,
    dislivello_positivo_m integer not null,
    dislivello_negativo_m integer not null,
    quota_minima_m integer,
    quota_massima_m integer,
    passo_effettivo_m integer,
    punti_quotati integer,
    punti jsonb not null,
    calcolato_il timestamptz not null,
    fonte text not null
);

grant usage on schema osm_cache to anon, authenticated;
grant select on osm_cache.sentieri_profilo to anon, authenticated;

-- Finestra di deploy: le RPC usano lunghezza_m prima del prossimo swap osm_nuovo.
alter table if exists osm.sentieri add column if not exists lunghezza_m double precision;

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
            '%' || replace(replace(replace(nullif(btrim(testo), ''), '\', '\\'), '%', '\%'), '_', '\_') || '%'
                as testo_like,
            '%' || replace(replace(replace(nullif(btrim(operatore), ''), '\', '\\'), '%', '\%'), '_', '\_') || '%'
                as operatore_like
    ),
    trovati as (
        select s.osm_id, s.tags, s.centro, s.lunghezza_m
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
                jsonb_build_object('type', 'relation', 'id', t.osm_id, 'tags', t.tags)
                || case
                    when t.centro is null then '{}'::jsonb
                    else jsonb_build_object('center', jsonb_build_object('lat', ST_Y(t.centro), 'lon', ST_X(t.centro)))
                end
                || case
                    when p.osm_id is null and t.lunghezza_m is null then '{}'::jsonb
                    else jsonb_strip_nulls(jsonb_build_object(
                      'profilo_aggregato', jsonb_strip_nulls(jsonb_build_object(
                        'lunghezza_km', coalesce(p.lunghezza_km, round((t.lunghezza_m / 1000.0)::numeric, 2)::double precision),
                        'dislivello_positivo_m', p.dislivello_positivo_m,
                        'dislivello_negativo_m', p.dislivello_negativo_m,
                        'quota_minima_m', p.quota_minima_m,
                        'quota_massima_m', p.quota_massima_m
                      ))
                    ))
                end
            ),
            '[]'::jsonb
        )
    )
    from trovati t
    left join osm_cache.sentieri_profilo p on p.osm_id = t.osm_id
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
                || case
                    when p.osm_id is null and s.lunghezza_m is null then '{}'::jsonb
                    else jsonb_strip_nulls(jsonb_build_object(
                      'profilo_aggregato', jsonb_strip_nulls(jsonb_build_object(
                        'lunghezza_km', coalesce(p.lunghezza_km, round((s.lunghezza_m / 1000.0)::numeric, 2)::double precision),
                        'dislivello_positivo_m', p.dislivello_positivo_m,
                        'dislivello_negativo_m', p.dislivello_negativo_m,
                        'quota_minima_m', p.quota_minima_m,
                        'quota_massima_m', p.quota_massima_m
                      ))
                    ))
                end
            ),
            '[]'::jsonb
        )
    )
    from osm.sentieri s
    left join osm_cache.sentieri_profilo p on p.osm_id = s.osm_id
    where s.osm_id = relation_id
$$;

-- Profilo altimetrico completo (aggregati + punti diradati) per un relation id.
create or replace function public.osm_leggi_profilo(relation_id bigint)
returns jsonb
language sql
stable
parallel safe
set search_path = extensions, pg_catalog
as $$
    select case
        when p.osm_id is null then null
        else jsonb_build_object(
            'osm_relation_id', p.osm_id,
            'lunghezza_km', p.lunghezza_km,
            'dislivello_positivo_m', p.dislivello_positivo_m,
            'dislivello_negativo_m', p.dislivello_negativo_m,
            'quota_minima_m', p.quota_minima_m,
            'quota_massima_m', p.quota_massima_m,
            'passo_effettivo_m', p.passo_effettivo_m,
            'punti_quotati', p.punti_quotati,
            'punti', p.punti,
            'calcolato_il', p.calcolato_il,
            'fonte', p.fonte
        )
    end
    from (select relation_id as osm_id) r
    left join osm_cache.sentieri_profilo p on p.osm_id = r.osm_id
$$;

grant execute on function
    public.osm_elemento_punto(char, bigint, extensions.geometry, jsonb),
    public.osm_cerca_sentieri(double precision, double precision, double precision, double precision, text, text, text, integer),
    public.osm_cerca_ricoveri(double precision, double precision, integer),
    public.osm_luoghi_nel_riquadro(double precision, double precision, double precision, double precision, integer),
    public.osm_leggi_sentiero(bigint),
    public.osm_leggi_geometria(bigint),
    public.osm_leggi_profilo(bigint),
    public.osm_info()
to anon, authenticated;