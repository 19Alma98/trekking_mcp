-- Cime (natural=peak) nel riquadro, campionate per fascia di quota cosi'
-- il LIMIT non trattiene solo i toponimi/peak bassi vicini al centro.
create or replace function public.osm_cime_nel_riquadro(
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
    peaks as (
        select
            l.osm_tipo,
            l.osm_id,
            l.geom,
            l.tags,
            case
                when coalesce(l.tags ->> 'ele', l.tags ->> 'ele:m', '') ~ '^[0-9]+([.,][0-9]+)?'
                then replace(split_part(coalesce(l.tags ->> 'ele', l.tags ->> 'ele:m'), ' ', 1), ',', '.')::double precision
                else null
            end as ele_m
        from osm.luoghi l
        cross join riquadro r
        where l.geom && r.g
          and l.tags ->> 'natural' = 'peak'
          and nullif(l.tags ->> 'name', '') is not null
    ),
    classificati as (
        select
            p.*,
            case
                when p.ele_m is null then -1
                when p.ele_m < 1000 then 0
                when p.ele_m < 2000 then 1
                when p.ele_m < 3000 then 2
                else 3
            end as fascia,
            ST_Centroid((select g from riquadro)) as centro
        from peaks p
    ),
    quotati as (
        select *
        from classificati
        where fascia >= 0
    ),
    per_fascia as (
        select *
        from (
            select
                q.*,
                row_number() over (
                    partition by q.fascia
                    order by q.geom <-> q.centro, q.ele_m desc nulls last
                ) as rn
            from quotati q
        ) x
        where rn <= greatest(1, least(greatest(limite, 1), 2000) / 4)
    ),
    senza_ele as (
        select *
        from (
            select
                c.*,
                row_number() over (order by c.geom <-> c.centro) as rn
            from classificati c
            where c.fascia = -1
        ) y
        where rn <= 50
    ),
    uniti as (
        select osm_tipo, osm_id, geom, tags from per_fascia
        union all
        select osm_tipo, osm_id, geom, tags from senza_ele
    ),
    ritagliati as (
        select *
        from uniti
        limit least(greatest(limite, 1), 2000)
    )
    select jsonb_build_object(
        'elements',
        coalesce(jsonb_agg(public.osm_elemento_punto(osm_tipo, osm_id, geom, tags)), '[]'::jsonb)
    )
    from ritagliati
$$;

grant execute on function
    public.osm_cime_nel_riquadro(double precision, double precision, double precision, double precision, integer)
to anon, authenticated;