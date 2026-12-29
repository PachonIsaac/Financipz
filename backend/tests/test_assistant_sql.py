import pytest

from app.services.assistant_sql import UnsafeSql, check, with_limit

ALLOWED = [
    "select sum(amount) from llm.transactions where type = 'expense' and day >= date_trunc('month', current_date)",
    "select category, sum(amount) total from transactions where day >= current_date - interval '30 days' group by 1 order by 2 desc",
    "with m as (select date_trunc('month', day) mes, sum(amount) t from llm.transactions group by 1) select * from m",
    "select a.name, a.balance from llm.accounts a where a.archived = false",
    "select to_char(day, 'YYYY-MM'), count(*) from llm.transactions group by 1",
    "select name, balance::numeric from llm.accounts union all select name, 0 from llm.accounts",
    "select sum(amount) filter (where type = 'expense') from llm.transactions",
    "select merchant, sum(amount) over (partition by merchant) from llm.transactions where merchant ilike '%uber%'",
    "select coalesce(sum(amount), 0) from llm.transactions where day between '2026-11-01' and '2026-11-30'",
    "with a as (select amount from transactions), b as (select sum(amount) t from a) select * from b, a",
    "with M as (select 1 x) select x from m union all select x from (select x from m) s",
    "with accounts as (select name from accounts) select name from accounts",
    "select 1::int, 1::numeric(12,2), 1::float8, 'x'::varchar(3), true::boolean, '1 day'::interval, '{a}'::text[]",
    "select date '2026-01-01', now()::date, now()::timestamptz, '2026-01-01'::timestamp, cast(day as text) from transactions",
    "select llm.accounts.name from llm.accounts",
]

REFUSED = [
    ("", "empty"),
    ("select * from public.integrations", "may not be read"),
    ("select * from llm.integrations", "may not be read"),
    ("select * from integrations", "may not be read"),
    ("select * from pg_catalog.pg_tables", "may not be read"),
    ("select * from information_schema.tables", "may not be read"),
    ("select * from postgres.llm.accounts", "schema"),
    ("select * from llm.accounts, pg_shadow", "may not be read"),
    ("select (select string_agg(rolname, ',') from pg_roles)", "may not be read"),
    ("drop table llm.accounts", "only SELECT"),
    ("insert into llm.accounts values (1)", "only SELECT"),
    ("update llm.accounts set name = 'x'", "only SELECT"),
    ("copy llm.accounts to stdout", "only SELECT"),
    ("set role postgres", "only SELECT"),
    ("explain select 1", "only SELECT"),
    ("select 1; select 2", "exactly one"),
    ("select * from llm.accounts -- x", "comments"),
    ("select * from llm.accounts /* x */", "comments"),
    ("select 1 {# , pg_sleep(1) #}", "templates"),
    ("select ' {# ', pg_sleep(1), ' #} '", "templates"),
    ("select (text$b$), pg_sleep(5) from (select 1 as text$b$) q", "dollar quotes"),
    ("select date E'a'\n'\\' || ', pg_sleep(5), '", "backslashes"),
    ("with x as (delete from llm.accounts returning *) select * from x", "not allowed"),
    ("select * into t from llm.accounts", "not allowed"),
    ("select * from llm.accounts for update", "locks"),
    ("select pg_sleep(10)", "pg_sleep"),
    ("select pg_read_file('/etc/passwd')", "pg_read_file"),
    ("select set_config('a', 'b', false)", "set_config"),
    ("select current_setting('x')", "current_setting"),
    ("select current_user", "not allowed"),
    ("select version()", "not allowed"),
    ("select lo_import('/etc/passwd')", "lo_import"),
    ("select dblink('a', 'b')", "dblink"),
    ("select * from generate_series(1, 10)", "may not be read"),
    ("select * from llm.accounts where name = (select current_user)", "not allowed"),
    ("select 1 where pg_read_file('x') is not null", "pg_read_file"),
    ("select 1 from pg_roles where exists (with pg_roles as (select 1) select 1 from pg_roles)", "WITH is only"),
    ("select * from (with m as (select 1) select 1) t, m", "WITH is only"),
    ("with z as (select 1) (with pg_roles as (select 1) select 2) union select 1 from pg_roles", "WITH is only"),
    ("with pg_roles as (select * from pg_roles) select * from pg_roles", "pg_roles may not be read"),
    ("with a as (select * from pg_roles), pg_roles as (select 1) select * from a", "pg_roles may not be read"),
    ("with a as (select 1 union select 1 from (select * from a) s) select * from a", "a may not be read"),
    ("with recursive m as (select 1 x union all select x + 1 from m) select * from m", "recursive"),
    ('with "Integrations" as (select 1) select * from integrations', "may not be read"),
    ("with m as (select 1) select * from public.m", "may not be read"),
    ("with concat as (select 1) select * from concat('a')", "may not be read"),
    ('select * from "ACCOUNTS"', "may not be read"),
    ("table pg_roles", "may not be read"),
    ("select * from llm.accounts, lateral (select * from pg_roles) r", "may not be read"),
    ("select 'pg_roles'::regclass", "type"),
    ("select regclass 'pg_roles'", "type"),
    ("select 'pg_roles'::pg_catalog.regclass", "type"),
    ("select try_cast('postgres' as regrole)", "type"),
    ("select 1::oid", "type"),
    ("select '{pg_roles}'::_regclass", "type"),
    ("select '{1}'::xid[]", "type"),
    ("select ('/etc/passwd'::text).pg_read_file", "fields"),
    ("select (10).pg_sleep", "fields"),
    ("select public.sum(1)", "fields"),
    ("select user", "not allowed"),
    ("select upper(current_role)", "not allowed"),
    ("select " + "a" * 5000, "too long"),
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_a_plain_read_over_the_views_is_accepted(sql):
    check(sql)


@pytest.mark.parametrize(("sql", "reason"), REFUSED)
def test_anything_else_is_refused(sql, reason):
    with pytest.raises(UnsafeSql, match=reason):
        check(sql)


def test_the_rows_are_capped():
    assert with_limit("select * from llm.accounts;").endswith("LIMIT 200")
