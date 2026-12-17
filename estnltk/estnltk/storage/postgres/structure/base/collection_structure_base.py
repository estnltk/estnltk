from psycopg2.sql import SQL, Literal, Identifier
from psycopg2.extensions import STATUS_BEGIN

from estnltk import logger
from estnltk.storage.postgres import structure_table_identifier
from estnltk.storage.postgres import retagged_structure_table_identifier
from estnltk.storage.postgres import collection_table_name
from estnltk.storage.postgres import pytype2dbtype
from estnltk.storage.postgres import collection_table_identifier
from estnltk.storage.postgres import get_index_name_hash

class CollectionStructureBase:
    def __init__(self, collection, version):
        self.collection = collection

        self._structure = None
        self._retagging_structure = None
        self._modified  = True
        self._base_columns = ['id', 'data']
        self.load()
        self.version = version

    def __bool__(self):
        return bool(self.structure)

    def __iter__(self):
        yield from self.structure

    def __contains__(self, item):
        return item in self.structure

    def __getitem__(self, item):
        return self.structure[item]

    def __eq__(self, other):
        if isinstance(other, self.__class__):
            return self.structure == other.structure
        return False

    @property
    def structure(self):
        if self._modified:
            self._structure = self.load()
            self._modified = False
        return self._structure

    @property
    def collection_base_columns(self):
        return self._base_columns

    def create_collection_table(self, meta_columns=None, description=None, create_index=False):
        """Creates collection table for storing Text objects with attached layers and (optional) metadata columns. 
           The types for meta columns can be int, bigint, float, str and datetime. For more information consult 
           the source code. 
           Optionally, if create_index==True, then creates GIN jsonb_path_ops indexes for attached layers stored 
           in jsonb data column of this collection. Note that it is recommended to postpone the index creation until 
           the table is filled with data. Indexes can be created later via calling collection.create_index(). 
        """
        storage = self.collection.storage
        storage.raise_if_view_based('create_collection_table')
        collection_name = self.collection.name
        assert storage.conn.autocommit == False
        assert isinstance(collection_name, str)

        columns = [SQL('id BIGSERIAL PRIMARY KEY'),
                   SQL('data jsonb')]
        if 'hidden' in self.collection_base_columns:
            columns.append( SQL('hidden BOOLEAN DEFAULT FALSE') )
        assert len(columns) == len(self.collection_base_columns), f'{columns} != {self.collection_base_columns}'
        if meta_columns is not None:
            for col_name, col_type in meta_columns.items():
                if col_name in self.collection_base_columns:
                    raise ValueError( ('(!) Invalid metadata column name {!r}: '+\
                                       'cannot use column names overlapping with '+\
                                       'base column names {!r}.').format(col_name, self.collection_base_columns) )
                columns.append(SQL('{} {}').format(Identifier(col_name), SQL(pytype2dbtype[col_type])))

        temp = SQL('TEMPORARY') if storage.temporary else SQL('')
        table_name = collection_table_name(collection_name)
        table = collection_table_identifier(storage, table_name)

        with storage.conn.cursor() as c:
            try:
                c.execute(SQL("CREATE {} TABLE {} ({});").format(
                    temp, table, SQL(', ').join(columns)))
                logger.debug(c.query.decode())
                if create_index:
                    c.execute(
                        SQL("CREATE INDEX {index} ON {table} USING gin ((data->'layers') jsonb_path_ops);").format(
                            index=Identifier( get_index_name_hash('%s_layer_data' % table_name) ), table=table))
                    if self.version >= '4.0':
                        c.execute(
                            SQL("CREATE INDEX {index} ON {table} USING gin ((data->'relation_layers') jsonb_path_ops);").format(
                                index=Identifier( get_index_name_hash('%s_relation_layer_data' % table_name) ), table=table) )
                    logger.debug(c.query.decode())
                if isinstance(description, str):
                    c.execute(SQL("COMMENT ON TABLE {} IS {}").format(
                        table, Literal(description)))
                    logger.debug(c.query.decode())
            except:
                storage.conn.rollback()
                raise
            finally:
                if storage.conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    storage.conn.commit()

    # =================================================
    #   Layer tagging (creation of new layers)         
    # =================================================

    def create_layer_info_table(self):
        """Creates table which contains information about collection's layers. 
           Note that this table does not store actual layers, but only describes layers. 
        """
        raise NotImplementedError

    def insert(self, layer, layer_type: str, meta: dict = None, loader: str = None, is_sparse: bool = False):
        """Inserts new layer description into the layer information table."""
        raise NotImplementedError

    def delete_layer(self, layer_name: str, omit_commit: bool=False):
        """Removes the layer from the layer information table."""
        self.collection.storage.raise_if_view_based('delete_layer')
        self._modified = True
        with self.collection.storage.conn.cursor() as c:
            try:
                c.execute(SQL("DELETE FROM {} WHERE layer_name={};").format(
                    structure_table_identifier(self.collection.storage, self.collection.name),
                    Literal(layer_name)
                )
                )
            except Exception:
                self.collection.storage.conn.rollback()
                raise
            finally:
                if self.collection.storage.conn.status == STATUS_BEGIN:
                    if not omit_commit: # commit can be omitted to avoid releasing a lock
                        # no exception, transaction in progress
                        self.collection.storage.conn.commit()
                    logger.debug(c.query.decode())

    def load(self, update_structure:bool =False, omit_commit: bool=False, omit_rollback: bool=False) -> dict:
        """Loads information about all layers from the layer information table."""
        raise NotImplementedError

    # =================================================
    #   Layer retagging (changing existing layers)     
    # =================================================

    def create_retagged_layer_info_table(self, omit_commit: bool=False):
        """Creates table containing information about layers currently being retagged. 
           The table is only created when layer retagging is initiated, and it can be 
           missing or empty if no layer is currently being retagged. 
           Note that this table does not store actual retagged layers, but only describes 
           retagged layers and retagging status. 
           The table contains all columns of the structure table (created via create_layer_info_table()), 
           and the following additional columns: 
           * 'retagger text'          -- retagger class name;
           * 'create_index bool'      -- whether to create a layer index after the completion;
           * 'n_blocks int, '         -- number of blocks (==workers retagging the layer). 
                                         if n_blocks=1, then there is only one worker retagging the layer; 
           * 'completed_blocks int[]' -- list of completed blocks; 
           This method was added in estnltk v1.7.6, collection version 4.0.
        """
        raise NotImplementedError

    def register_retagging(self, layer, layer_type: str, retagger_name: str, n_blocks: int=1, meta: dict = None, 
                                 loader: str = None, is_sparse: bool = False, create_index: bool = False, 
                                 omit_commit: bool=False):
        """Registers a retagging of an existing layer by inserting a new retagging job into the table. 
           If retagged_layer_info_table does not exist, then creates it beforehand. 
           Note: this method does not check that information inserted into the table is valid, the 
           validation must be performed before the insertion. 
           Use omit_commit=True to avoid committing (e.g. in order to preserve a lock). 
           This method was added in estnltk v1.7.6, collection version 4.0.
        """
        raise NotImplementedError

    def update_retagging(self, layer_name: str, retagger_name: str, completed_block: int, 
                               omit_commit: bool=False, omit_rollback: bool=False):
        """Updates retagging status of an existing layer by marking a block as completed. 
           Provides minimal validation before the data insertion:
           a) checks that layer_name is currently being retagged by retagger_name;
           b) checks that completed_block < n_blocks (if n_blocks is not None);
           c) checks that completed_block is not in completed_blocks already;
           The update is atomic, so parallel workers can safely call it at the same time. 
           Returns tuple (n_blocks, completed_blocks) after the update.
           This method was added in estnltk v1.7.6, collection version 4.0.
        """
        raise NotImplementedError

    def remove_retagging(self, layer_name: str, omit_commit: bool=False):
        """Removes layer's retagging entry from the retagged_layer_info_table. 
           Note: this method does validate that the retagging job has been completed and that deletion 
           is safe and reasonable. The validation must be performed before the deletion. 
           This method was added in estnltk v1.7.6, collection version 4.0. 
        """
        self.collection.storage.raise_if_view_based('remove_retagging')
        self._modified = True
        with self.collection.storage.conn.cursor() as c:
            try:
                c.execute(SQL("DELETE FROM {} WHERE layer_name={};").format(
                    retagged_structure_table_identifier(self.collection.storage, self.collection.name),
                    Literal(layer_name)
                ))
            except Exception:
                self.collection.storage.conn.rollback()
                raise
            finally:
                if self.collection.storage.conn.status == STATUS_BEGIN:
                    if not omit_commit: # commit can be omitted to avoid releasing a lock
                        # no exception, transaction in progress
                        self.collection.storage.conn.commit()
                    logger.debug(c.query.decode())

    def load_retagging_structure(self, update_structure:bool =False, omit_commit: bool=False, omit_rollback: bool=False):
        """Loads information about layers currently being retagged from the retagged_layer_info_table. 
           If retagged_layer_info_table does not exist or there are no layers currently being retagged, 
           then returns an empty dict. 
           Note: for backwards compatibility, the default implementation of this method always returns 
           an empty dict. 
           This method was added in estnltk v1.7.6, collection version 4.0.
        """
        return {}