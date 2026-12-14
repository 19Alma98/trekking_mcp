-- Sentieri il cui TRACCIATO passa entro `raggio_m` da un punto, con la distanza
-- minima tracciato-punto in metri (`distanza_m`).
--
-- Perche' una funzione nuova accanto a `osm_cerca_sentieri`:
-- - "sentieri verso il Mucrone" deve trovare i sentieri che ci passano, non
--   quelli che hanno "Mucrone" scritto nel nome (il GTA Oropa - Rifugio Coda
--   passa sulla Bocchetta del Lago ma nei tag non nomina il Mucrone);
-- - la distanza dal centro del riquadro del sentiero penalizza i sentieri lunghi:
--   Biella - Oropa parte in citta' ma ha il centro a chilometri di distanza.
--
-- Con `partenza_lat/lon` restituisce anche `distanza_partenza_m`: il server la
-- usa per preferire, tra i sentieri che arrivano alla meta, quelli che passano
-- anche dal punto di partenza.
--
-- Dati (c) contributori OpenStreetMap, licenza ODbL.

set check_function_bodies = off;

create or replace function public.osm_sentieri_attorno(
    lat double precision,
    lon double precision,
    raggio_m integer,
    ref text default null,
    operatore text default null,
    testo text default null,
    partenza_lat double precision default null,
    partenza_lon double precision default null,
    limite integer default 2000
)
returns jsonb
language sql
stable
parallel safe
set search_path = extensions, pg_catalog
as $$
    with parametri as (
        select
            ST_SetSRID(ST_MakePoint(lon, lat), 4326) as punto,
            case
                when partenza_lat is null or partenza_lon is null then null
                else ST_SetSRID(ST_MakePoint(partenza_lon, partenza_lat), 4326)::geography
            end as partenza,
            least(greatest(raggio_m, 1), 50000)::double precision as raggio
    ),
    riquadro as (
        -- Prefiltro su indice GiST (geometria in gradi), poi ST_DWithin esatto in metri.
        select
            p.*,
            ST_Expand(
                p.punto,
                p.raggio / 111320.0 / greatest(cos(radians(lat)), 0.2)
            ) as g
        from parametri p
    ),
    filtri as (
        select
            nullif(btrim(osm_sentieri_attorno.ref), '') as ref,
            nullif(btrim(operatore), '') as operatore,
            '%' || replace(replace(replace(nullif(btrim(testo), ''), '\', '\\'), '%', '\%'), '_', '\_') || '%'
                as testo_like,
            '%' || replace(replace(replace(nullif(btrim(operatore), ''), '\', '\\'), '%', '\%'), '_', '\_') || '%'
                as operatore_like
    ),
    vicini as (
        select
            s.osm_id,
            s.tags,
            s.centro,
            s.lunghezza_m,
            ST_Distance(t.geom::geography, r.punto::geography) as distanza_m,
            case when r.partenza is null then null else ST_Distance(t.geom::geography, r.partenza) end
                as distanza_partenza_m
        from osm.sentieri s
        join osm.sentieri_tracciato t on t.osm_id = s.osm_id
        cross join riquadro r
        cross join filtri f
        where t.geom && r.g
          and ST_DWithin(t.geom::geography, r.punto::geography, r.raggio)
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
        order by distanza_m
        limit least(greatest(limite, 1), 5000)
    )
    select jsonb_build_object(
        'elements',
        coalesce(
            jsonb_agg(
                jsonb_build_object('type', 'relation', 'id', v.osm_id, 'tags', v.tags)
                || jsonb_build_object('distanza_m', round(v.distanza_m))
                || case
                    when v.distanza_partenza_m is null then '{}'::jsonb
                    else jsonb_build_object('distanza_partenza_m', round(v.distanza_partenza_m))
                end
                || case
                    when v.centro is null then '{}'::jsonb
                    else jsonb_build_object('center', jsonb_build_object('lat', ST_Y(v.centro), 'lon', ST_X(v.centro)))
                end
                || case
                    when p.osm_id is null and v.lunghezza_m is null then '{}'::jsonb
                    else jsonb_strip_nulls(jsonb_build_object(
                      'profilo_aggregato', jsonb_strip_nulls(jsonb_build_object(
                        'lunghezza_km', coalesce(p.lunghezza_km, round((v.lunghezza_m / 1000.0)::numeric, 2)::double precision),
                        'dislivello_positivo_m', p.dislivello_positivo_m,
                        'dislivello_negativo_m', p.dislivello_negativo_m,
                        'quota_minima_m', p.quota_minima_m,
                        'quota_massima_m', p.quota_massima_m
                      ))
                    ))
                end
                order by v.distanza_m
            ),
            '[]'::jsonb
        )
    )
    from vicini v
    left join osm_cache.sentieri_profilo p on p.osm_id = v.osm_id
$$;

grant execute on function
    public.osm_sentieri_attorno(
        double precision, double precision, integer, text, text, text, double precision, double precision, integer
    )
to anon, authenticated;
