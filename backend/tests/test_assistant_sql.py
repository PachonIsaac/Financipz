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
