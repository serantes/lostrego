"""EXPLAIN: how a query would be run, without running it.

It asks the same functions that run the queries, so that what it tells is what
they are going to do.
"""

import time

from .core import (
    MAIN_LABEL,
    check_cancel,
    decode,
    display,
    is_subdb,
    open_table,
    table_names,
)
from .expressions import Node, find
from .query import (
    DEFAULT_QUERY_LIMIT,
    Result,
    make_plan,
    only_counts,
    table_order,
)

# To tell how many records there are in a range they have to be counted.
MAX_COUNTED = 200_000
MAX_SECONDS = 0.5


def count_records(env, txn, query, plan, cancel=None):
    """Count the records to read; return the count and if it is all of them."""
    count, deadline = 0, time.monotonic() + MAX_SECONDS
    with txn.cursor(plan.database) as cursor:
        for key, value in plan.records(cursor):
            if query.table is None and is_subdb(env, txn, key, value):
                continue
            check_cancel(cancel)
            if count >= MAX_COUNTED or time.monotonic() > deadline:
                return count, False
            count += 1
    return count, True


def explain_access(plan, query):
    """Yield the steps that tell which keys are read."""
    def shown(raw):
        return display(decode(raw, plan.codecs[0], plan.flags['integerkey']))

    limits = plan.limits
    if plan.points:
        yield 'Access', ('Straight to one key' if len(plan.points) == 1
                         else f'Straight to {len(plan.points)} keys')
        return
    if plan.narrowed:
        yield 'Access', 'A range of keys'
        if limits.prefix:
            yield 'Prefix', shown(limits.prefix)
        if limits.lower:
            yield 'From', shown(limits.lower)
        if limits.upper is not None:
            yield 'To', shown(limits.upper)
        return
    reason = 'there is no WHERE'
    if query.where is not None:
        reason = 'WHERE does not limit the key'
        if Node('field', 'key') in find(query.where, 'field'):
            reason = 'the conditions on the key cannot limit it'
            if plan.flags['reverse_key']:
                reason = 'keys with reverse_key cannot be limited'
    yield 'Access', f'The whole table: {reason}'


def table_label(name):
    """Name of a table for the user."""
    return MAIN_LABEL if name is None else name


def explain_joins(txn, plan, query):
    """Yield a step for each joined table."""
    for join, source in zip(query.joins, plan.joined):
        entries = txn.stat(source.database)['entries']
        yield f'Join {join.name}', (
            f'{table_label(join.table)}, {entries:n} records: straight to '
            f'the key for each row, {join.text}'
            + ('. Without a match, nulls' if join.left else '')
            + f'. Formats: key {source.codecs[0]}, value {source.codecs[1]}')


def explain_order(txn, plan, query):
    """Yield the steps after reading the records of a SELECT."""
    limit = DEFAULT_QUERY_LIMIT if query.limit is None else query.limit
    stop = (f'On having {query.offset + limit} rows'
            + (', the limit without LIMIT' if query.limit is None else ''))
    if query.grouped:
        yield 'Groups', ('One for each different GROUP BY' if query.group
                         else 'A single one')
        stop = 'After reading everything, because of the groups'
    if query.distinct:
        yield 'DISTINCT', 'The different rows are kept in memory'
    if query.order:
        followed = table_order(txn, plan, query)
        if followed is None:
            yield 'Order', 'The rows are sorted in memory'
            stop = 'After reading everything, to sort it'
        else:
            yield 'Order', ('That of the table'
                            + (', from the end' if followed.backward else ''))
            if followed.texts:
                yield 'Note', ('If some key is not a text, everything is read '
                               'and sorted'
                               + ('. The keys are checked first'
                                  if followed.backward else ''))
    yield 'Stops', stop


def explain(manager, query, codecs=('auto', 'auto'), cancel=None):
    """Tell how a query would be run, as a ``Result`` with its steps."""
    steps = []
    with manager.read(buffers=True) as txn:
        env = manager.env
        database = open_table(env, txn, query.table)
        entries = txn.stat(database)['entries']
        if query.table is None:
            entries -= len(table_names(env, txn))
        plan = make_plan(env, txn, query, codecs)
        flags = [flag for flag, active in plan.flags.items() if active]
        label = table_label(query.table)
        steps += [
            ('Query', query.action.upper() + (
                '' if query.action == 'select' else ', not run')),
            ('Table', f'{label}: {entries:n} records'
             + (f' ({", ".join(flags)})' if flags else '')),
            ('Formats', f'key {plan.codecs[0]}, value {plan.codecs[1]}')]
        if query.action == 'insert':
            steps.append(('Writes', f'{len(query.rows):n} new records'))
        elif only_counts(query):
            steps.append(('Access', 'None: LMDB keeps the count'))
        elif (query.action == 'delete' and query.where is None
                and query.table is not None):
            steps.append(('Writes', 'Empties the table, without reading it'))
        else:
            steps += explain_access(plan, query)
            steps += explain_joins(txn, plan, query)
            count, exact = ((entries, True) if not plan.narrowed
                            else count_records(env, txn, query, plan, cancel))
            steps.append(('Records', f'{"" if exact else "More than "}'
                                     f'{count:n} of {entries:n}'))
            if query.where is not None:
                steps.append(('WHERE', 'Checked on each of them' + (
                    ', before joining if it can be' if query.joins else '')))
            if query.action == 'select':
                steps += explain_order(txn, plan, query)
            else:
                steps.append(('Writes', 'Those that meet the condition, after '
                                        'asking' if query.where is not None
                              else 'All of them, after asking'))
    return Result(['Step', 'Detail'], [list(step) for step in steps])
