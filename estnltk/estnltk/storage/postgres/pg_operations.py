from psycopg2.sql import SQL, Identifier, Literal
from psycopg2.extensions import STATUS_BEGIN, TRANSACTION_STATUS_INERROR

import warnings
import hashlib

from estnltk import logger
from estnltk.storage.postgres import structure_table_name
from estnltk.storage.postgres import retagged_structure_table_name
from estnltk.storage.postgres import collection_table_name
from estnltk.storage.postgres import layer_table_name
from estnltk.storage.postgres import fragment_table_name
from estnltk.storage.postgres import layer_ngrams_table_name
from estnltk.storage.postgres import retagged_layer_table_name

pytype2dbtype = {
    "int": "integer",
    "bigint": "bigint",
    "float": "double precision",
    "str": "text",
    'datetime': 'timestamp'
}


PG_IDENTIFIER_MAX_LEN = 63
"""
The maximum length for PostgreSQL's identifier (e.g. table or index name). 
Note that the length is in bytes. The current value should be virtually a standard, 
and you should change this only when you are connecting to a PostgreSQL's database 
that has been recompiled with a customized identifier length. For details, see:
https://www.postgresql.org/docs/current/datatype-character.html#DATATYPE-CHARACTER-SPECIAL-TABLE
"""


def create_schema(storage):
    assert storage.conn.autocommit == False
    with storage.conn.cursor() as c:
        try:
            c.execute(SQL("CREATE SCHEMA {};").format(Identifier(storage.schema)))
        except:
            storage.conn.rollback()
            raise
        finally:
            if storage.conn.status == STATUS_BEGIN:
                # no exception, transaction in progress
                storage.conn.commit()

def schema_exists(storage, omit_commit: bool=False):
    return_value = False
    with storage.conn.cursor() as c:
        c.execute(SQL('SELECT EXISTS (SELECT 1 from information_schema.schemata '
                      'WHERE schema_name={}) ').format(Literal(storage.schema)))
        return_value = c.fetchone()[0]
    if not omit_commit:
        # make a commit to avoid 'idle in transaction' status
        storage.conn.commit()
    return return_value

def delete_schema(storage):
    assert storage.conn.autocommit == False
    with storage.conn.cursor() as c:
        try:
            c.execute(SQL("DROP SCHEMA {} CASCADE;").format(Identifier(storage.schema)))
        except:
            storage.conn.rollback()
            raise
        finally:
            if storage.conn.status == STATUS_BEGIN:
                # no exception, transaction in progress
                storage.conn.commit()

def table_identifier(storage, table_name):
    identifier = Identifier(table_name)
    if storage.temporary:
        return identifier
    return SQL('{}.{}').format(Identifier(storage.schema), identifier)


"""
Relation kinds used in a table-based schema. 
These labels represent table relations in `pg_catalog.pg_class`: 
`'r'` -- ordinary table; `'p'` -- partitioned table (logically one table 
but physically split into several smaller tables). 
"""
TABLE_RELKINDS = ('r', 'p')
"""
Relation kinds used in a view-based schema. 
Labels that represent views in `pg_catalog.pg_class`: 
`'v'` -- ordinary view; `'m'` -- materialized view (view that persists the 
results in a table-like form). 
Note that 'm' is currently excluded from VIEW_RELKINDS (not implemented).
"""
VIEW_RELKINDS  = ('v',) # plain views only; 'm' (materialized) is excluded

def get_relation_kinds(storage, relation_names, omit_commit=False, omit_rollback=False):
    """Maps existing relations of storage.schema to pg_class.relkind; missing ones are absent. 
       Use this function to detect types of relations (ordinary table, view etc).
    """
    if not omit_rollback and storage.conn.info.transaction_status == TRANSACTION_STATUS_INERROR:
        # rollback an aborted transaction, so that a new one can be started. 
        # this removes "psycopg2.errors.InFailedSqlTransaction: current transaction 
        # is aborted, commands ignored until end of transaction block"
        storage.conn.rollback()
    with storage.conn.cursor() as c:
        c.execute(SQL("SELECT c.relname, c.relkind FROM pg_catalog.pg_class c "
                      "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                      "WHERE n.nspname = {} AND c.relname = ANY({});"
                      ).format(Literal(storage.schema), Literal(list(relation_names))))
        kinds = dict(c.fetchall())
    if not omit_commit:
        # make a commit to avoid 'idle in transaction' status
        storage.conn.commit()
    return kinds


def table_exists(storage, table_name, omit_commit: bool=False, omit_rollback: bool=False, relkinds=None):
    if storage.temporary:
        raise NotImplementedError("don't know how to check existence of temporary table: {!r}".format(table_name))
    if relkinds is None:
        # Detect whether the current schema is ordinary (table_based) or view_based?
        relkinds = VIEW_RELKINDS if getattr(storage, 'view_based', False) else TABLE_RELKINDS
    current_kinds = get_relation_kinds(storage, [table_name], omit_commit, omit_rollback)
    return current_kinds.get(table_name) in relkinds


def get_all_table_names(storage, omit_commit: bool=False, view_based: bool=False):
    if storage.closed():
        return None
    table_names = []
    table_type = 'BASE TABLE' if not view_based else 'VIEW'
    with storage.conn.cursor() as c:
        c.execute(SQL(
            "SELECT table_name FROM information_schema.tables WHERE table_schema=%s AND table_type=%s"),
            [storage.schema, table_type])
        table_names = [row[0] for row in c.fetchall()]
    if not omit_commit:
        # make a commit to avoid 'idle in transaction' status
        storage.conn.commit()
    return table_names


def get_all_tables(storage, omit_commit: bool=False, view_based: bool=False):
    if storage.closed():
        return None
    tables = []
    table_type = 'BASE TABLE' if not view_based else 'VIEW'
    with storage.conn.cursor() as c:
        sql = SQL(
            "SELECT table_name, "
            "pg_size_pretty(pg_total_relation_size({schema}||'.'||table_name)), "
            "obj_description(({schema}||'.'||table_name)::regclass), "
            "S.n_live_tup "
            "FROM information_schema.tables "
            "LEFT JOIN pg_stat_user_tables S ON S.relname = table_name AND S.schemaname = table_schema "
            "WHERE table_schema={schema} AND table_type={table_type};").format( \
                schema=Literal(storage.schema), table_type=Literal(table_type))
        logger.debug(sql.as_string(context=storage.conn))
        c.execute(sql)
        tables = {row[0]: {'total_size': row[1], 'comment': row[2], 'rows': row[3]} for row in c}
    if not omit_commit:
        # make a commit to avoid 'idle in transaction' status
        storage.conn.commit()
    return tables


def get_table_comment(storage, table_name, omit_commit: bool=False):
    '''Fetches and returns comment of the given table from the database.'''
    if storage.closed():
        return None
    result = None
    with storage.conn.cursor() as c:
        query = SQL("SELECT obj_description(c.oid, 'pg_class') AS comment "+\
                    "FROM pg_catalog.pg_class c "+\
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "+\
                    "WHERE n.nspname = {schema} "+\
                    "AND c.relname = {table_name}").format(schema=Literal(storage.schema), \
                                                           table_name=Literal(table_name))
        logger.debug(query.as_string(context=storage.conn))
        c.execute( query )
        result = c.fetchone()
    if not omit_commit:
        # make a commit to avoid 'idle in transaction' status
        storage.conn.commit()
    return result[0] if result is not None else result


def get_total_size(storage, table_name_prefixes=None, omit_commit: bool=False):
    '''Finds a total size of tables in this storage, or, alternatively, 
       an aggregate size over tables prefixed with given table_name_prefixes. 

       Returns
       -------
       (int, str)
           total_bytes (int): Sum of sizes in bytes.
           pretty_size (str): Human-readable size (e.g., '123 MB').
    '''
    if storage.closed():
        return None, None
    prefix_patterns = None
    if table_name_prefixes is not None:
        assert isinstance(table_name_prefixes, list)
        assert all([isinstance(p, str) for p in table_name_prefixes])
        # Trim whitespace and skip empty prefixes
        table_name_prefixes = [p.strip() for p in table_name_prefixes if p and p.strip()]
        if table_name_prefixes:
            # Build LIKE patterns for "starts with": prefix || '%'
            prefix_patterns = [p + '%' for p in table_name_prefixes]
    with storage.conn.cursor() as c:
        sql = SQL(
            "SELECT "
            "COALESCE(SUM(pg_total_relation_size(format('%I.%I', t.table_schema, t.table_name)::regclass)), 0) "
            "AS total_bytes, "
            "pg_size_pretty(COALESCE(SUM(pg_total_relation_size(format('%I.%I', t.table_schema, t.table_name)::regclass)), 0)) " 
            "AS pretty_size "
            "FROM information_schema.tables AS t "
            "WHERE t.table_schema = {schema} "
            "AND t.table_type = 'BASE TABLE'").format(schema=Literal(storage.schema))
        if prefix_patterns is not None:
            sql = SQL("{} AND t.table_name LIKE ANY({})").format( sql, Literal(prefix_patterns) )
        logger.debug(sql.as_string(context=storage.conn))
        c.execute(sql)
        row = c.fetchone()
        total_bytes, pretty = row if row is not None else (0, "0 bytes")
    if not omit_commit:
        # make a commit to avoid 'idle in transaction' status
        storage.conn.commit()
    return int(total_bytes), str(pretty)


def drop_table(storage, table_name: str, cascade: bool = False):
    assert storage.conn.autocommit == False
    if cascade:
        sql = SQL('DROP TABLE {} CASCADE;')
    else:
        sql = SQL('DROP TABLE {};')
    with storage.conn.cursor() as c:
        try:
            c.execute(sql.format(table_identifier(storage, table_name)))
        except Exception:
            storage.conn.rollback()
            raise
        finally:
            if storage.conn.status == STATUS_BEGIN:
                # no exception, transaction in progress
                storage.conn.commit()
                logger.debug(c.query.decode())


def is_empty(storage, table=None, table_identifier=None):
    # An optimized function to quickly find out if a collection / table is empty
    # (should work relatively fast even on large tables)
    with storage.conn:
        if table_identifier is not None:
            with storage.conn.cursor() as c:
                c.execute(SQL("SELECT NOT EXISTS (SELECT 1 FROM {} LIMIT 1)").format(table_identifier))
                return c.fetchone()[0]
        with storage.conn.cursor() as c:
            c.execute(SQL("SELECT NOT EXISTS (SELECT 1 FROM {}.{} LIMIT 1)").format(Identifier(storage.schema), Identifier(table)))
            return c.fetchone()[0]


def count_rows(storage, table=None, table_identifier=None):
    # Convenient way of using connections and cursors as context managers:
    # https://www.psycopg.org/docs/usage.html#with-statement
    with storage.conn:
        if table_identifier is not None:
            with storage.conn.cursor() as c:
                c.execute(SQL("SELECT count(*) FROM {}").format(table_identifier))
                return c.fetchone()[0]
        with storage.conn.cursor() as c:
            c.execute(SQL("SELECT count(*) FROM {}.{}").format(Identifier(storage.schema), Identifier(table)))
            nrows = c.fetchone()[0]
            return nrows


def get_index_name_hash(index_name: str):
    '''Computes SHA-1 hash for the given index name and returns `f'idx_sha1_{hash_hexdigest}'`.'''
    hash_hexdigest = hashlib.sha1( str(index_name).encode('utf8') ).hexdigest()
    return f'idx_sha1_{hash_hexdigest}'

def index_exists(storage, index_name: str):
    '''Checks whether the given index exists in the pg_indexes table of this storage. 
       Only works for user-visible indexes, but not for invalid or in-progress indexes.'''
    query = SQL("""SELECT EXISTS ( SELECT 1 FROM pg_indexes """+
                """WHERE schemaname = {} AND indexname = {} );""")
    with storage.conn.cursor() as cur:
        cur.execute( query.format(Literal(storage.schema), Literal(index_name)) )
        logger.debug(cur.query.decode())
        exists = cur.fetchone()[0]
        return exists


def collection_table_identifier(storage, collection_name):
    table_name = collection_table_name(collection_name)
    return table_identifier(storage, table_name)


def structure_table_identifier(storage, collection_name):
    table_name = structure_table_name(collection_name)
    return table_identifier(storage, table_name)


def retagged_structure_table_identifier(storage, collection_name):
    table_name = retagged_structure_table_name(collection_name)
    return table_identifier(storage, table_name)


def layer_table_identifier(storage, collection_name, layer_name, layer_type='detached'):
    if layer_type=='detached':
        return table_identifier(storage, layer_table_name(collection_name, layer_name))
    elif layer_type=='fragmented':
        return table_identifier(storage, fragment_table_name(collection_name, layer_name))
    else:
        error_msg = \
          "(!) layer_table_identifier not implemented for layer type: {!r}".format(layer_type)
        raise NotImplementedError( error_msg )


def layer_ngrams_table_identifier(storage, collection_name, layer_name):
    return table_identifier(storage, layer_ngrams_table_name(collection_name, layer_name))

def retagged_layer_table_identifier(storage, collection_name, layer_name):
    return table_identifier(storage, retagged_layer_table_name(collection_name, layer_name))


def layer_table_exists(storage, collection_name, layer_name, layer_type='detached', omit_commit: bool=False, omit_rollback: bool=False):
    if layer_type=='detached':
        return table_exists(storage, layer_table_name(collection_name, layer_name), omit_commit=omit_commit, omit_rollback=omit_rollback)
    elif layer_type=='fragmented':
        return table_exists(storage, fragment_table_name(collection_name, layer_name), omit_commit=omit_commit, omit_rollback=omit_rollback)
    else:
        error_msg = \
          "(!) Checking table's existence not implemented for layer type: {!r}".format(layer_type)
        raise NotImplementedError( error_msg )


def layer_ngrams_table_exists(storage, collection_name, layer_name, omit_commit: bool=False, omit_rollback: bool=False):
    table_name = layer_ngrams_table_name(collection_name, layer_name)
    return table_exists(storage, table_name, omit_commit=omit_commit, omit_rollback=omit_rollback)

def retagged_layer_table_exists(storage, collection_name, layer_name, omit_commit: bool=False, omit_rollback: bool=False):
    '''Check for the existence of the retagged table. Only available if the layer is currently being retagged.'''
    table_name = retagged_layer_table_name(collection_name, layer_name)
    return table_exists(storage, table_name, omit_commit=omit_commit, omit_rollback=omit_rollback)

def collection_table_exists(storage, collection_name, omit_commit: bool=False, omit_rollback: bool=False):
    table_name = collection_table_name(collection_name)
    return table_exists(storage, table_name, omit_commit=omit_commit, omit_rollback=omit_rollback)


def structure_table_exists(storage, collection_name, omit_commit: bool=False, omit_rollback: bool=False):
    table_name = structure_table_name(collection_name)
    return table_exists(storage, table_name, omit_commit=omit_commit, omit_rollback=omit_rollback)

def retagged_structure_table_exists(storage, collection_name, omit_commit: bool=False, omit_rollback: bool=False):
    table_name = retagged_structure_table_name(collection_name)
    return table_exists(storage, table_name, omit_commit=omit_commit, omit_rollback=omit_rollback)


def drop_collection_table(storage, collection_name, cascade: bool = False):
    table_name = collection_table_name(collection_name)
    drop_table(storage, table_name, cascade=cascade)


def drop_structure_table(storage, collection_name):
    table_name = structure_table_name(collection_name)
    drop_table(storage, table_name)


def drop_retagged_structure_table(storage, collection_name):
    table_name = retagged_structure_table_name(collection_name)
    drop_table(storage, table_name)


def drop_layer_ngrams_table(storage, collection_name, layer_name):
    table_name = layer_ngrams_table_name(collection_name, layer_name)
    drop_table(storage, table_name)


def drop_retagged_layer_table(storage, collection_name, layer_name):
    table_name = retagged_layer_table_name(collection_name, layer_name)
    drop_table(storage, table_name)


def drop_layer_table(storage, collection_name, layer_name, cascade=False, layer_type='detached'):
    if layer_type=='detached':
        table_name = layer_table_name(collection_name, layer_name)
        drop_table(storage, table_name, cascade=cascade)
    elif layer_type=='fragmented':
        table_name = fragment_table_name(collection_name, layer_name)
        drop_table(storage, table_name, cascade=cascade)
    else:
        error_msg = \
          "(!) Removing layer table not implemented for layer type: {!r}".format(layer_type)
        raise NotImplementedError( error_msg )


def drop_all_storage_tables(storage):
    # Delete the whole storage, including dependent tables
    for collection in storage.collections[:]:
        storage.delete_collection(collection, cascade=True)
    drop_table(storage, '__collections')


def check_collection_name( collection_name: str ):
    if '__' in collection_name:
        return 'ERROR', f'(!) Please do not use "__" in the collection name ({collection_name!r}).'
    instruction_str = 'Please keep collection name shorter than 30 chars, and prefer '+\
                      'ASCII alphanumeric characters whenever possible. '
    structure_table_id = structure_table_name(collection_name)
    if len( structure_table_id.encode("utf-8") ) >= PG_IDENTIFIER_MAX_LEN:
        # Note: < PG_IDENTIFIER_MAX_LEN, because we have to reserve at least 1 byte for 
        # the _pkey index of the structure table (to make index name different from table name)
        return 'ERROR', f'(!) Collection name {collection_name!r} is too long! '+instruction_str
    elif PG_IDENTIFIER_MAX_LEN == 63 and len( collection_name.encode("utf-8") ) >= 30:
        return 'WARNING', f'Collection name {collection_name!r} is rather long, '+\
                           'it can cause issues with naming layer tables. '+instruction_str
    return 'OK', 'This collection name appears OK.'


def check_layer_name( collection_name: str, layer_name: str, layer_type: str ):
    if '__' in layer_name:
        return 'ERROR', f'(!) Please do not use "__" in the layer name ({layer_name!r}).'
    instruction_str = 'Please make layer name shorter, and prefer ASCII '+\
                      'alphanumeric characters whenever possible. '
    if layer_type == 'detached':
        layer_table_id = layer_table_name(collection_name, layer_name)
    elif layer_type == 'fragmented':
        layer_table_id = fragment_table_name(collection_name, layer_name)
    else:
        return 'ERROR', f'(!) Unexpected layer type {layer_type!r}.'
    if len( layer_table_id.encode("utf-8") ) >= PG_IDENTIFIER_MAX_LEN:
        # Note: < PG_IDENTIFIER_MAX_LEN, because we have to reserve at least 1 byte for 
        # the _pkey index of the layer table (to make index name different from table name)
        return 'ERROR', f'(!) Layer table name {layer_table_id!r} exceeds {PG_IDENTIFIER_MAX_LEN-1}. '+\
                         instruction_str
    return 'OK', 'This layer name appears OK.'
