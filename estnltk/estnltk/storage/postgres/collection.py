import collections
import json
import re
import time
from contextlib import contextmanager
from typing import Sequence, Dict, Union, Optional
import warnings

import pandas
import psycopg2
from psycopg2.extensions import STATUS_BEGIN
from psycopg2.sql import SQL, Identifier, Literal, DEFAULT

from estnltk import logger
from estnltk_core import Layer
from estnltk_core import RelationLayer
from estnltk_core.taggers import RelationTagger
from estnltk_core.taggers import MultiLayerTagger
from estnltk_core.taggers import Retagger
from estnltk.converters import dict_to_layer
from estnltk.converters import dict_to_text
from estnltk.converters import layer_to_dict
from estnltk.converters import layer_to_json
from estnltk_core.layer_operations import create_ngram_fingerprint_index
from estnltk.storage import postgres as pg
from estnltk.storage.postgres import BufferedTableInsert
from estnltk.storage.postgres import CollectionDetachedLayerInserter
from estnltk.storage.postgres import CollectionTextObjectInserter
from estnltk.storage.postgres import CollectionMultiLayerInserter
from estnltk.storage.postgres import is_empty
from estnltk.storage.postgres import count_rows
from estnltk.storage.postgres import drop_layer_table
from estnltk.storage.postgres import drop_layer_ngrams_table
from estnltk.storage.postgres import fragment_table_name
from estnltk.storage.postgres import layer_table_exists
from estnltk.storage.postgres import layer_table_identifier
from estnltk.storage.postgres import layer_table_name
from estnltk.storage.postgres import layer_ngrams_table_name
from estnltk.storage.postgres import layer_ngrams_table_identifier
from estnltk.storage.postgres import structure_table_exists
from estnltk.storage.postgres import structure_table_identifier
from estnltk.storage.postgres import table_exists
from estnltk.storage.postgres import layer_ngrams_table_exists
from estnltk.storage.postgres import get_index_name_hash
from estnltk.storage.postgres import check_layer_name
from estnltk.storage.postgres import index_exists
from estnltk.storage.postgres import collection_table_identifier
from estnltk.storage.postgres import retagged_layer_table_name
from estnltk.storage.postgres import retagged_layer_table_identifier
from estnltk.storage.postgres import retagged_layer_table_exists
from estnltk.storage.postgres import retagged_structure_table_identifier
from estnltk.storage.postgres.queries.missing_layer_query import MissingLayerQuery
from estnltk.storage.postgres.queries.missing_layer_query import MissingRetaggedLayerQuery
from estnltk.storage.postgres.queries.slice_query import SliceQuery


class PgCollectionException(Exception):
    pass


RowMapperRecord = collections.namedtuple("RowMapperRecord", ["layer", "meta"])

class PgCollection:
    """
    Collection of Text objects and their metadata in the database.
    
    Allows to:
    * insert Text objects along with metadata and attached layers;
    * insert detached layers (incl. parallelization of layer creation via blocks);
    * retag (change) existing detached layers (incl. parallelization via blocks);
    * query/iterate metadata of the collection;
    * query/iterate over Text objects and their layers;
    * export json layer content into a database table;
    
    Creating/accessing a collection
    ================================
    You can create a new collection via storage class, e.g.
    
        # Connect to the storage
        storage = PostgresStorage(...)
        
        # Create a new collection
        collection = storage.add_collection('my_collection')
    
    In order to retrieve an existing collection, use indexing
    operator of the storage:
    
        # Retrieve existing collection
        collection = storage['my_collection']
    
    ! Do not create PgCollection objects via constructor.
    
    Document insertion
    ====================
    Collection's insert() method provides a context manager, which 
    allows buffered insertion of Text objects into database.
    
    Example 1. Insert Text objects with metadata, but without annotation layers:
        # Create collection with metadata columns
        storage.add_collection( 'my_collection', 
                                meta=OrderedDict([('my_meta', 'str')]) )
        
        # Insert into the collection
        with collection.insert() as collection_insert:
            collection_insert( Text( ... ), key=0, meta_data={'my_meta':'A'} )
            collection_insert( Text( ... ), key=1, meta_data={'my_meta':'B'} )
            ...
    
    Example 2. Insert annotated Text objects:
        # Create collection
        storage.add_collection('my_collection')
        
        # Insert into the collection
        with collection.insert() as collection_insert:
            collection_insert( Text( ... ).tag_layer('words') )
            collection_insert( Text( ... ).tag_layer('words') )
            ...

    You can insert new Text objects into the collection as long as the
    collection does not have any detached layers. Once a detached layer
    is added to the collection, new Text objects can no longer be
    inserted.
    
    Attached layers
    =================
    If you insert Text objects with layers, these layers become "attached 
    layers", meaning that they are stored in the same table as Text objects, 
    and these layers will be retrieved with Text objects in a single document 
    access (see below for details).
    Note that attached layers are determined on the insertion of the first 
    Text: all the following inserted Text objects must have the same layers
    as the first Text.

    Detached layers
    ====================
    A detached layer is a layer that is stored in a separate table.
    If you iterate/query over documents of the collection, you can choose which
    detached layers you want to retrieve with the results.

    You can add detached layers to the collection after documents (with or without
    attached layers) have been inserted. Note that adding a detached layer freezes
    collection's size -- after that new documents cannot be added to the collection.
    You can create detached layers with a tagger:

            # Insert layers with a tagger
            collection.create_layer( tagger=tagger, mode='new' )

    Alternatively, you can use collection.add_layer(...) method to first add a new
    detached layer to the structure of the collection:

            # Add a template of the layer (an empty layer with correct attribute values)
            collection.add_layer( layer_template=tagger.get_layer_template() )

    After that, you can parallelize layer creation via launching separate tagging
    processes over different blocks of documents in the collection:

            # Insert layers with a tagger (first job)
            collection.create_layer_block( tagger=tagger, (2, 0) )

            # Insert layers with a tagger (second job)
            collection.create_layer_block( tagger=tagger, (2, 1) )

    Note that each parallel tagging process must be launched inside a different database
    connection.
    
    If you have a MultiLayerTagger, which tags multiple layers simultaneously on 
    a document, you can apply it on the collection via the method create_layers:
    
            # Insert multiple layers
            assert isinstance(multi_layer_tagger, MultiLayerTagger)
            collection.create_layers( tagger=multi_layer_tagger )
    
    Analogously to `create_layer_block()`, there is a method `create_layers_block()` 
    for tagging blocks of multiple layers. 

    Retagging layers
    ====================
    An existing detached layer can be changed with a Retagger via the method 
    retag_layer:

            # Retag (change) an existing layer
            assert isinstance(retagger, Retagger)
            collection.retag_layer( retagger )

    The retagged layer is written into a separate table, which replaces the 
    old layer table once all documents have been retagged. Layers that have 
    dependent layers (layers that use them as parent or enveloping layer) 
    cannot be retagged. Use the parameter `sparse` to change sparsity of the 
    layer. If the structure of the layer changes (e.g. retagger adds or 
    removes attributes), this must be reflected in retagger.output_attributes. 

    Retagging can also be parallelized via blocks. First, start the retagging 
    (only once), and then retag blocks (each block in a separate process/
    database connection):

            collection.start_retagging( retagger, n_blocks=2 )
            # first process
            collection.retag_layer_block( retagger, (2, 0) )
            # second process
            collection.retag_layer_block( retagger, (2, 1) )

    Once all blocks have been completed, the retagging is finished automatically. 
    Use finish_retagging( layer_name ) to finish the retagging manually, and 
    abort_retagging( layer_name ) to discard an unfinished retagging. 

    Single document access
    =======================
    If you want to retrieve a single document from the collection, you can get
    the document (Text object) via indexing operator:

            # set (detached) layers you want to retrieve
            collection.selected_layers = [ layer_1, layer_2 ]

            # retrieve the document via index
            collection[index]

    In order to retrieve metadata of a single document, use the collection.meta
    with indexing operator:

            # retrieve metadata of the document via index
            collection.meta[index]

    This returns dictionary with metadata values. You can also get a reduced
    dictionary that only has values of specific metadata columns, e.g.

            # retrieve only values of specific metadata columns
            collection.meta[index, [meta_column_1, meta_column_2]]


    Querying/Iterating
    ====================
    You can iterate over the collection via select() method, which yields a
    read-only sub collection of texts (a PgSubCollection object):

            # Iterate over the whole collection
            for text_id, text_obj in collection.select():
                # to something with text_id and text_obj
                ...

    Use parameter `query` in collection.select() to add more constraints to
    retrievable documents, e.g. query=SubstringQuery('laula') instructs to yield
    only documents with substring 'laula'.

    Use parameter `layers` in collection.select() to specify which (detached)
    layers will be retrieved with documents (alternatively, you can set layers via
    collection.selected_layers).

    Use parameter `collection_meta` in collection.select() to specify a list of
    metadata columns which values will be retrieved along with text_id, text_obj:

            data_iterator = collection.select(collection_meta=['meta_column_1'])
            for  text_id, text_obj, meta  in  data_iterator:
                # to something with text_id, text_obj and meta
                ...

    In order to iterate over metadata of documents (without Text objects), you
    can use the slice operator on collection.meta:

            # retrieve metadata of all documents
            collection.meta[0:]

            # retrieve metadata of documents starting from the index `start`
            collection.meta[start:]

    This returns a PgCollectionMetaSelection object, which can be iterated for
    metadata dictionaries.

    Removing layers
    ====================
    You can delete a detached layer in the following manner:

            collection.delete_layer( layer_name )

    Attached layers cannot be deleted.

    Removing collection
    ====================
    You can remove the whole collection via storage's delete_collection() method:

            storage.delete_collection(collection.name)

    More information
    ====================
    * https://github.com/estnltk/estnltk/blob/main/tutorials/storage/storing_text_objects_in_postgres.ipynb
    """

    def __init__(self, name: str, storage, temporary: bool = False, version='0.0'):
        """
        Initializes a new PgCollection object.

        **Important:** Do not create PgCollection objects via this constructor.
        Instead, create collections via storage class, e.g.

            # Connect to the storage
            storage = PostgresStorage(...)

            # Create a new collection
            collection = storage.add_collection('my_collection')

        In order to retrieve an existing collection, use indexing
        operator of the storage:

            # Retrieve existing collection
            collection = storage['my_collection']

        """
        assert isinstance(name, str), name
        assert name.islower(), name
        assert name.isidentifier(), name
        if '__' in name:
            raise PgCollectionException('collection name must not contain double underscore: {!r}'.format(name))
        self.name = name
        self.storage = storage
        self._temporary = temporary
        self._structure = None
        if version == '0.0':
            self._structure = pg.v00.CollectionStructure(self)
        elif version == '1.0':
            self._structure = pg.v10.CollectionStructure(self)
        elif version == '2.0':
            self._structure = pg.v20.CollectionStructure(self)
        elif version == '3.0':
            self._structure = pg.v30.CollectionStructure(self)
        elif version == '4.0':
            self._structure = pg.v40.CollectionStructure(self)
        else:
            raise ValueError("version must be '0.0', '1.0', '2.0', '3.0' or '4.0'")
        self.version = version

        self._meta = None
        self._column_names = None
        self._selected_layers = None
        self._is_empty = not self.exists() or is_empty(self.storage, self.name)

    @property
    def structure(self):
        return self._structure

    @property
    def layers(self):
        if self._is_empty:
            return []
        return list(self._structure)

    @property
    def meta(self):
        if self._meta is None:
            self._meta = pg.PgCollectionMeta(self)
        return self._meta

    @property
    def column_names(self):
        if self._column_names is None:
            self._column_names = self._structure.collection_base_columns + self.meta.columns
        return self._column_names

    @property
    def selected_layers(self):
        if self._selected_layers is None:
            if not self.exists():
                raise PgCollectionException('collection {!r} does not exist'.format(self.name))
            if self._is_empty:
                return []
            self._selected_layers = [layer for layer, properties in self._structure.structure.items()
                                    if properties['layer_type'] == 'attached']
        return self._selected_layers

    @selected_layers.setter
    def selected_layers(self, layers: list):
        assert isinstance(layers, list)
        assert all(isinstance(l, str) for l in layers)
        for layer in layers:
            if layer not in self._structure:
                raise ValueError('The collection {!r} does not have layer {!r}.'.format(
                                                                       self.name, layer))
            layer_type = self._structure[layer]['layer_type']
            if layer_type not in {'attached', 'detached'}:
                raise TypeError(('Cannot select {} layer {!r}. Only attached and detached '+\
                                 'layers can be selected.').format(layer_type, layer))
        self._selected_layers = self.dependent_layers(layers)

    def dependent_layers(self, selected_layers):
        """Returns selected layers along with their ancestor layers.

           Returned layers are topologically ordered according to dependencies.
           The latter provides a correct order for loading and re-attaching detached layers.
        """
        if not self.exists():
            raise PgCollectionException('collection {!r} does not exist'.format(self.name))
        
        layers_extended = []

        def include_dep(layer):
            if layer is None:
                return
            for dep in (self._structure[layer]['parent'], self._structure[layer]['enveloping']):
                include_dep(dep)
            if layer not in layers_extended:
                layers_extended.append(layer)

        for layer in selected_layers:
            if layer not in self._structure:
                raise pg.PgCollectionException('there is no layer {!r} in the collection {!r}'.format(
                                               layer, self.name))
            include_dep(layer)

        return layers_extended

    def refresh(self, omit_commit: bool=False, omit_rollback: bool=False):
        """Reloads layer structure table of this collection. 
        Motivation: if any tabled layers have been inserted or 
        removed by a separate user/thread/job, this updates the 
        layer information.
        
        By default, reloading the structure involves making a commit 
        after the query. If you need to discard the commit (e.g. 
        in order to preserve a lock), set omit_commit=True.
        
        By default, if the current transaction has been aborted due 
        to an error, this function also makes a rollback, and starts 
        a new transaction. If you need to discard that behaviour, 
        set omit_rollback=True.
        """
        self._structure.load(update_structure=True, 
                             omit_commit=omit_commit, 
                             omit_rollback=omit_rollback)

    def create_index(self):
        """Create index for the collection table.
        """
        if not self.exists():
            raise PgCollectionException('collection {!r} does not exist'.format(self.name))
        self.storage.raise_if_view_based('create_index')
        assert self.storage.conn.autocommit == False
        with self.storage.conn.cursor() as c:
            try:
                c.execute(
                    SQL("CREATE INDEX {index} ON {table} USING gin ((data->'layers') jsonb_path_ops)").format(
                        index=Identifier( get_index_name_hash('%s_layer_data' % self.name) ),
                        table=pg.collection_table_identifier(self.storage, self.name)))
                if self.version >= '4.0':
                    c.execute(
                        SQL("CREATE INDEX {index} ON {table} USING gin ((data->'relation_layers') jsonb_path_ops)").format(
                            index=Identifier( get_index_name_hash('%s_relation_layer_data' % self.name) ),
                            table=pg.collection_table_identifier(self.storage, self.name)))
            except Exception:
                self.storage.conn.rollback()
                raise
            finally:
                if self.storage.conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    self.storage.conn.commit()

    def create_layer_index(self, layer_name:str, index_type:str='data', ngram_index:Optional[Dict[str, int]]=None):
        """Create index for detached layer table.
        
           Although index can be created for empty layer table, it is recommended 
           to create the index afterwards, after the table has been filled with data, 
           as this ensures that the resulting index is a compact and well-optimized. 

           Args:
                layer_name: str
                    Name of the layer for which the index is created. Must be a 
                    detached or fragmented layer. 
                index_type: str
                    Type of the index. Two possible values:
                    * 'data' -- creates an index over layer's spans or relations; 
                    * 'ngram_index' -- creates an index over n-gram data of the layer; 
                ngram_index: Dict[str, int]
                    Optional. Specifies n-gram data column names along with the corresponding 
                    n values which will be indexed if index_type=='ngram_index'. 
                    If not provided, then ngram index is parsed from the comment of 
                    the existing ngram table (only works with ngram indexes created 
                    with estnltk's version 1.7.6+).
                    (default: None).
        """
        if not self.exists():
            raise PgCollectionException('collection {!r} does not exist'.format(self.name))
        self.storage.raise_if_view_based('create_layer_index')
        if not isinstance(index_type, str) or index_type not in ['data', 'ngram_index']:
            raise ValueError("(!) index_type value must be one of the following {'data', 'ngram_index'}.")
        if index_type == 'ngram_index':
            if ngram_index is None:
                # Attempt to parse layer_ngram index from the comment of the ngram table
                ngram_index = self.get_layer_ngram_index_dict(layer_name)
            if ngram_index is None:
                raise ValueError("(!) Unable to get ngram_index from the ngram table comment. "+\
                                 "Please provide ngram_index parameter.")
            elif not isinstance(ngram_index, dict) or (isinstance(ngram_index, dict) and \
                not all(isinstance(k, str) and isinstance(v, int) for k,v in ngram_index.items())):
                raise ValueError(f"(!) ngram_index must be Dict[str, int], not {type(ngram_index)}.")
        # Attempt to load the structure
        if layer_name not in self._structure:
            self.refresh()
        if layer_name not in self._structure:
            # Note: at this point, the structure should already exist
            # ( created by add_layer(...) function )
            raise PgCollectionException(("Layer {!r} is missing from collection's structure. " + \
                                         "Use collection.add_layer(...) to update the structure " + \
                                         "before using this method.").format(layer_name))
        layer_struct = self._structure[layer_name]
        layer_type = layer_struct.get('layer_type')
        if layer_type == 'fragmented': 
            layer_table = fragment_table_name(self.name, layer_name)
        elif layer_type == 'detached': 
            layer_table = layer_table_name(self.name, layer_name)
        else:
            raise PgCollectionException(f'cannot index, the layer {layer_name!r} is {layer_type}. '+\
                                         'Please use collection.create_index() instead.')
        assert self.storage.conn.autocommit == False
        conn = self.storage.conn
        conn.commit()
        conn.autocommit = False
        with conn.cursor() as cur:
            try:
                # create jsonb index
                if index_type == 'data':
                    if layer_struct.get('relation_layer', False):
                        # Index for relation layer
                        cur.execute(SQL(
                            "CREATE INDEX {index} ON {schema}.{table} USING gin ((data->'relations') jsonb_path_ops);").format(
                            schema=Identifier(self.storage.schema),
                            index=Identifier( get_index_name_hash('%s_relations' % layer_table) ),
                            table=Identifier(layer_table)))
                        logger.debug(cur.query.decode())
                    else:
                        # Index for span layer
                        cur.execute(SQL(
                            "CREATE INDEX {index} ON {schema}.{table} USING gin ((data->'spans') jsonb_path_ops);").format(
                            schema=Identifier(self.storage.schema),
                            index=Identifier( get_index_name_hash('%s_spans' % layer_table) ),
                            table=Identifier(layer_table)))
                        logger.debug(cur.query.decode())
                elif index_type == 'ngram_index':
                    # create ngram array index
                    layer_table = layer_ngrams_table_name(self.name, layer_name)
                    for column in ngram_index:
                        cur.execute(SQL(
                            "CREATE INDEX {index} ON {schema}.{table} USING gin ({column});").format(
                            schema=Identifier(self.storage.schema),
                            index=Identifier( get_index_name_hash('%s_%s' % (layer_table, column)) ),
                            table=Identifier(layer_table),
                            column=Identifier(column)))
                        logger.debug(cur.query.decode())
            except Exception as layer_indexing_error:
                conn.rollback()
                raise PgCollectionException("can't index layer {!r}".format(layer_name)) from layer_indexing_error
            finally:
                if conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    conn.commit()


    def drop_index(self):
        """Drop index of the collection table.
        """
        if not self.exists():
            raise PgCollectionException('collection {!r} does not exist'.format(self.name))
        self.storage.raise_if_view_based('drop_index')
        assert self.storage.conn.autocommit == False
        with self.storage.conn.cursor() as c:
            try:
                c.execute(
                    SQL("DROP INDEX {schema}.{index}").format(
                        schema=Identifier(self.storage.schema),
                        index=Identifier( get_index_name_hash('%s_layer_data' % self.name) )))
                if self.version >= '4.0':
                    c.execute(
                        SQL("DROP INDEX {schema}.{index}").format(
                            schema=Identifier(self.storage.schema),
                            index=Identifier( get_index_name_hash('%s_relation_layer_data' % self.name) )))
            except Exception:
                self.storage.conn.rollback()
                raise
            finally:
                if self.storage.conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    self.storage.conn.commit()

    
    def extend(self, other: 'PgCollection'):
        """
        Extends this collection with texts from the other collection. 
        Inserts texts of other collection along with metadata, attached and 
        detached layers into this collection.
        Assumes that two collections have the same metadata columns and 
        layer structure (same attached and detached layers).
        # TODO: this is an untested functionality
        # TODO: make it work ?
        """
        if not self.exists():
            raise PgCollectionException('collection {!r} does not exist'.format(self.name))
        if not other.exists():
            raise PgCollectionException('collection {!r} does not exist'.format(other.name))
        self.storage.raise_if_view_based('extend')
        if self.column_names != other.column_names:
            raise PgCollectionException("can't extend: different collection meta")
        if self._structure != other._structure:
            raise PgCollectionException("can't extend: structures are different")
        assert self.storage.conn.autocommit == False
        with self.storage.conn.cursor() as cursor:
            try:
                cursor.execute(SQL('INSERT INTO {} SELECT * FROM {}'
                                   ).format(pg.collection_table_identifier(self.storage, self.name),
                                            pg.collection_table_identifier(other.storage, other.name)))
                for layer_name, struct in self._structure.structure.items():
                    if struct['layer_type'] == 'detached':
                        cursor.execute(SQL('INSERT INTO {} SELECT * FROM {}').format(
                                layer_table_identifier(self.storage, self.name, layer_name),
                                layer_table_identifier(self.storage, other.name, layer_name)))
            except Exception:
                self.storage.conn.rollback()
                raise
            finally:
                if self.storage.conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    self.storage.conn.commit()


    @contextmanager
    def insert(self, buffer_size=10000, query_length_limit=5000000):
        """Context manager for buffered insertion of Text objects into the collection.
        Optionally, metadata and keys of insertable Text objects can be specified during
        the insertion.

        If inserted Text objects contain layers, then these layers become "attached
        layers", meaning that they are stored in the same table as Text objects,
        and these layers will be retrieved with Text objects in a single document 
        access. 
        After the first Text object has been inserted, the attached layers of the
        collection are frozen. Which means that other insertable Text objects must
        have exactly the same layers (and attached layers cannot be changed after
        the first insertion).

        Note that you can insert new Text objects into the collection as long as the
        collection does not have any detached layers. After a detached layer has been
        added to the collection, the size of the collection is frozen and new Texts
        cannot be inserted via this method.
        Be aware: there is no guarding mechanism that stops one from adding a detached
        layer while the insertion of Text objects is still in progress. It's up for
        users to avoid this situation, as this would mess up the integrity of the
        collection.

        Example usage 1. Insert Text objects with metadata, but w/o annotation layers::

            # Create collection w metadata
            storage.add_collection('my_collection', meta=OrderedDict([('my_meta', 'str')]))

            # Insert into the collection
            with collection.insert() as collection_insert:
                collection_insert( Text( ... ), key=0, meta_data={'my_meta':'A'} )
                collection_insert( Text( ... ), key=1, meta_data={'my_meta':'B'} )
                ...

        Example usage 2. Insert annotated Text objects::

            # Create collection
            storage.add_collection('my_collection')

            # Insert into the collection
            with collection.insert() as collection_insert:
                collection_insert( Text( ... ).tag_layer('words') )
                collection_insert( Text( ... ).tag_layer('words') )
                ...
        
        :param buffer_size: int
            Maximum buffer size (in table rows) for the insert query. 
            If the size is met or exceeded, the insert buffer will be flushed.
            (Default: 10000)
        :param query_length_limit: int
            Soft approximate insert query length limit in unicode characters. 
            If the limit is met or exceeded, the insert buffer will be flushed.
            (Default: 5000000)

        """
        self.storage.raise_if_view_based('insert')
        with CollectionTextObjectInserter(self, query_length_limit = query_length_limit,
                                                buffer_size = buffer_size ) as text_inserter:
            yield text_inserter


    def exists(self, omit_commit: bool=False, omit_rollback: bool=False):
        """
        Returns True if collection tables exist.
        
        By default, database queries required for checking the existence 
        of the collection will have clearing rollbacks before them (if the 
        current transaction is in error state) and they will be completed 
        with commits. Use flags omit_commit and omit_rollback to remove 
        these behaviours (e.g. if you want to preserve explicit locks).
        """
        collection_table = table_exists(self.storage, self.name, 
                                             omit_commit=omit_commit, omit_rollback=omit_rollback)
        structure_table = structure_table_exists(self.storage, self.name, 
                                             omit_commit=omit_commit, omit_rollback=omit_rollback)
        assert collection_table is structure_table, \
            ('Collection {!r} has inconsistent table structure: '+\
             'collection_table_exists: {}, '+\
             'collection_structure_table_exists: {}').format(self.name, collection_table, structure_table)
        return collection_table

    def select_fragment_raw(self, fragment_name, parent_layer_name, query=None, ngram_query=None):
        """Args:
            fragment_name:
            collection_name:
            parent_layer_name:
            query:
            ngram_query:

        Returns:
            Iterator of tuples.
            Each tuple has 6 elements:
                text_id
                text
                parent_id
                parent_layer
                fragment_id
                fragment_layer
        """
        if not self.exists():
            raise PgCollectionException('collection {!r} does not exist'.format(self.name))
        
        warnings.simplefilter("always", DeprecationWarning)
        warnings.warn('Method collection.select_fragment_raw(...) is deprecated. ', 
                       DeprecationWarning)
        warnings.simplefilter("ignore", DeprecationWarning)
        
        # 1. Build query
        q = SQL("""
            SELECT
              {text_table}.id, {text_table}.data, {parent_table}.id, {parent_table}.data,
              {fragment_table}.id, {fragment_table}.data
            FROM
              {text_table}, {parent_table}, {fragment_table}
            WHERE
              {fragment_table}.parent_id = {parent_table}.id AND {parent_table}.text_id = {text_table}.id
            """)
        q = q.format(
            text_table=pg.collection_table_identifier(self.storage, self.name),
            parent_table=layer_table_identifier(self.storage, self.name, parent_layer_name),
            fragment_table=layer_table_identifier(self.storage, self.name, fragment_name, layer_type='fragmented'))

        sql_parts = [q]

        if query is not None:
            # build constraint on fragment's data column
            sql_parts.append(SQL('AND'))
            sql_parts.append(query.eval())

        if ngram_query is not None:
            # build constraint on fragment's ngram index
            ngram_q = SQL(" AND ").join(SQL(self._build_column_ngram_query(q, col, fragment_name))
                                        for col, q in ngram_query)
            sql_parts.append(SQL('AND'))
            sql_parts.append(ngram_q)

        q = SQL(' ').join(sql_parts)

        # 2. Execute query
        logger.debug(q.as_string(self.storage.conn))
        with self.storage.conn.cursor() as c:
            c.execute(q)
            for row in c.fetchall():
                text_id, text_dict, parent_id, parent_dict, fragment_id, fragment_dict = row
                text = dict_to_text(text_dict)
                parent_layer = dict_to_layer(parent_dict, text)
                fragment_layer = dict_to_layer(fragment_dict, text)
                yield text_id, text, parent_id, parent_layer, fragment_id, fragment_layer

    def select(self,
               query=None,
               layers: Sequence[str] = None,
               collection_meta: Sequence[str] = None,
               progressbar: str = None,
               return_index: bool = True,
               itersize: int= 10,
               keep_all_texts: bool = True):
        """
        Creates a query / selection over text objects of the collection. 

        :param query:
            query objects specifying selection criteria. 
            this can be a composition of multiple query objects, joined by 
            "|" and "&" operators.
        :param layers:
            names of selected layers that will be attached to returned text objects. 
            dependencies are included automatically
        :param collection_meta:
            names of collection's meta attributes that will be yielded with every 
            text object.
        :param progressbar:
            progressbar for iteration. no progressbar by default.
            possible values: None, 'ascii', 'unicode' or 'notebook'
        :param return_index: bool
            whether collection id-s will be yielded with text objects.
            default: True
        :param itersize: int
            the number of simultaneously yielded elements
        :param keep_all_texts: bool
            whether collection's text objects are yielded even if they contain 
            empty layers in quieried sparse layers. 
            by default, this option is switched on, and as a result, collection's text 
            objects are retrieved even if their sparse layers are emtpy. 
            if switched off, then text objects that contain empty layers in any of the 
            quieried sparse layer tables will be excluded from the results. 
            this can speed up the query. 
            this parameter affects both selected layers and layers specified in query.  
        :return: PgSubCollection
            a read-only subset of this collection, which can be iterated and further 
            sub-selected
        """
        if not self.exists():
            raise PgCollectionException('collection {!r} does not exist'.format(self.name))

        return pg.PgSubCollection(collection=self,
                                  selection_criterion=pg.WhereClause(collection=self, query=query),
                                  selected_layers=layers,
                                  meta_attributes=collection_meta,
                                  progressbar=progressbar,
                                  return_index=return_index,
                                  itersize=itersize,
                                  keep_all_texts=keep_all_texts
                                  )

    def __len__(self):
        return count_rows(self.storage, self.name)


    def _select_by_key_query(self, key):
        """ Returns a SQL select statement that selects a single text by the given key from the collection. 
            Used in the __getitem__ method.
        """
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist".format(self.name))
        
        collection_identifier = pg.collection_table_identifier(self.storage, self.name)
        # Condition: select by the given key
        # Validate the key
        if key is None or not isinstance(key, int):
            raise ValueError('(!) Invalid key value: {!r}. Use integer'.format( key ))
        # Construct selection_criterion
        select_by_key_sql = SQL('{table}."id" = {key}').format(table=collection_identifier, key=Literal(key))
        # Construct query
        selected_detached_layers = [layer for layer in self.selected_layers if self.structure[layer]['layer_type'] == 'detached']
        selected_columns = pg.SelectedColumns(collection=self, layers=selected_detached_layers, 
                                              collection_meta=(), include_layer_ids=False)
        if selected_detached_layers:
            # Query includes detached_layers
            # Build a FROM clause with joins to required detached layers
            from_clause = pg.FromClause(self, [])
            for layer in selected_detached_layers:
                # Note: the join_type is determined automatically based on sparsity of the layer:
                # * LEFT JOIN for sparse layer tables
                # * INNER JOIN for non-sparse layer tables
                from_clause &= pg.FromClause( self, [ layer_table_name(self.name, layer) ] )
            query = SQL("SELECT {} FROM {} WHERE {}").format(SQL(', ').join(selected_columns),
                                                                       from_clause,
                                                                       select_by_key_sql)
        else:
            # No detached_layers
            query = SQL("SELECT {} FROM {} WHERE {}").format(SQL(', ').join(selected_columns),
                                                             collection_identifier,
                                                             select_by_key_sql)
        return query

    def __getitem__(self, item):

        if isinstance(item, int):
            cursor = self.storage.conn.cursor()
            cursor.execute( self._select_by_key_query( item ) )
            result = cursor.fetchone()
            cursor.close()

            if result:
                return pg.PgSubCollection.assemble_text_object(
                    text_dict=result[1], layer_dicts=result[2:],
                    selected_layers=self.selected_layers, structure=self.structure)
            else:
                raise KeyError("Index {!r} is outside of the collection".format(item))

        if isinstance(item, slice):
            
            if item.step is not None:
                raise KeyError("Invalid index slice {!r}".format(item))

            return self.select(
                query=SliceQuery(item.start, item.stop), layers=self.selected_layers,
                collection_meta=None, return_index=False)

        raise KeyError(item)

    def __iter__(self):
        yield from self.select(layers=self.selected_layers, return_index=False)

    def count_values(self, layer, attr, **kwargs):
        """Count attribute values in the collection.
        Warning: could lead to memory failure on extremely large collections.
        """
        counter = collections.Counter()
        for i, t in self.select(layers=[layer], **kwargs):
            counter.update(t[layer].count_values(attr))
        return counter

    # =================================================
    #   Layer tagging (creation of new layers)         
    # =================================================
    #
    #  Tagging workflow for detached layers:
    #   1) add_layer(...) registers the tagging of a layer in the 
    #      structure table ({collection}__structure), and creates 
    #      an empty layer table ({collection}__{layer}__{layer_type});
    #   2) create_layer_block(...) (one or more parallel workers) applies the
    #      tagger for creating layers and writes results into the layer table. 
    #      Every processed Text gets a row in the layer table (except for 
    #      sparse layers, where empty layers are excluded from the table);
    #   3) create_layers_block(...) (one or more parallel workers) applies a 
    #      multi-layer tagger for creating layers and writing simultaneously 
    #      into multiple layer tables. 
    #  create_layer(...) performs single layer tagging using a single worker. 
    #  create_layers(...) performs multi-layer tagging using a single worker. 
    #
    #  Tagging workflow for fragmented layers:
    #  create_fragmented_layer(...) performs a fragmented layer tagging using 
    #      a single worker. While detached layer tables store at maximum one 
    #      layer per processed Text, fragmented layer tables can store multiple 
    #      layer instances per processed Text. 
    #

    def add_layer(self, layer_template: Union[Layer, RelationLayer],
                        layer_type: str = 'detached',
                        meta: Dict[str, str] = None,
                        create_index: bool = False,
                        ngram_index: Dict[str, int]=None,
                        create_ngram_index: bool = False,
                        sparse: bool = False) -> None:
        """
        Adds detached or fragmented layer to the collection. You can use this 
        method to add an empty layer to the collection that will be filled in
        with data later. Conditions:

        * the collection must already contain some documents before the layer can be added.
          After adding a layer, new documents can no longer be inserted into the collection;
        * this method should be called only once, even if the layer creation is spread among
          multiple processes/threads;

        Layer must be specified by a template layer. The function fails only if 
        the layer is already present or the database schema is in an inconsistent 
        state. 
        One should set create_index only if one plans to search specific elements 
        from the layer. 

        Args:
            layer_template: Union[Layer, RelationLayer]
                A template which is used as a basis on creating the new layer.
                Note that collection version 4.0 is required for adding relation 
                layers.
            layer_type: str
                Must be one of the following: {'detached', 'fragmented'}.
                See also: PostgresStorage.TABLED_LAYER_TYPES
            meta: Dict[str, str]
                Specifies table column names and data types to create for storing additional
                meta information. E.g. meta={"sum": "int", "average": "float"}.
                See `pytype2dbtype` in `pg_operations` for supported types.
            create_index: bool
                Whether to create an index on json column (default: False)
            ngram_index: Dict[str, int]
                (deprecated) Optional. Specifies layer's attributes for which to 
                create an ngram index columns. If not specified, the no ngram index 
                columns are created for this layer. 
                This parameter deprecated. Will be removed in a future version, 
                please use ``create_layer_ngram_index`` for creating ngram index. 
                (default: None).
            create_ngram_index: bool
                (deprecated) Whether to create an array index over columns specified in 
                ngram_index. This parameter deprecated. Will be removed in a future 
                version, please use ``create_layer_ngram_index`` for creating ngram 
                index. 
                (default: False) 
            sparse: bool
                Whether the layer table is created as a sparse tabel which means
                that empty layers are not stored in the table.
                The layer search and iteration process is faster on sparse tables.
                Note that collection version 3.0 is required for sparse tables.
        """
        # Check existence of the collection
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist, can't add layer".format(self.name))
        self.storage.raise_if_view_based('add_layer')
        # Check input arguments
        if isinstance( layer_template, RelationLayer ) and self.version < '4.0':
            raise PgCollectionException( ("Relation layers cannot be added in collection version {!r}. "+\
                                          "Version 4.0+ is required.").format(self.version) )

        if not isinstance( layer_template, (Layer, RelationLayer) ):
            raise TypeError('(!) layer_template must be an instance of Layer or RelationLayer')

        if sparse and self.version < '3.0':
            raise PgCollectionException( ("Sparse tables are not supported in collection version {!r}. "+\
                                          "Version 3.0+ is required.").format(self.version) )

        if layer_type not in pg.PostgresStorage.TABLED_LAYER_TYPES:
            raise PgCollectionException("Unexpected layer type {!r}. Supported layer types are: {!r}".format(layer_type, \
                                                                     pg.PostgresStorage.TABLED_LAYER_TYPES))

        # Validate layer name (check table identifier)
        status, validation_message = check_layer_name( self.name, layer_template.name, layer_type )
        if status == 'ERROR':
            logger.error(validation_message)
            raise PgCollectionException(validation_message)
        elif status == 'WARNING':
            logger.warning(validation_message)

        # Check existence of the layer
        if self.layers is not None and layer_template.name in self.layers:
            raise PgCollectionException("The {!r} layer already exists.".format(layer_template.name))

        if create_ngram_index or ngram_index is not None:
            warnings.warn('(!) Creating layer ngram index tables via add_layer(...) method is '+\
                          'deprecated, setting create_ngram_index and ngram_index has no effect '
                          'here. Please use `create_layer_ngram_index` for creating ngram index. '+\
                          'This can be done after the layer insertion has been completed.')

        conn = self.storage.conn
        conn.commit()
        conn.autocommit = False
        with conn.cursor() as cur:
            try:
                # A) insert the layer to the structure table
                structure_table_id = structure_table_identifier(self.storage, self.name)
                # EXCLUSIVE locking -- this mode allows only reads from the table 
                # can proceed in parallel with a transaction holding this lock mode.
                # Prohibit all other modification operations such as delete, insert, 
                # update, create index.
                # (https://www.postgresql.org/docs/9.4/explicit-locking.html)
                cur.execute(SQL('LOCK TABLE ONLY {} IN EXCLUSIVE MODE').format(structure_table_id))

                # Refresh the structure
                self.refresh(omit_commit=True, omit_rollback=True)

                # Validate conditions again (in case collection has been modified by another thread)
                if self._is_empty:
                    raise PgCollectionException("the collection is empty".format(layer_template.name))

                if layer_template.name in list(self._structure):
                    raise PgCollectionException("The {!r} layer already exists.".format(layer_template.name))

                if layer_table_exists(self.storage, self.name, layer_template.name, layer_type=layer_type, 
                                                                      omit_commit=True, omit_rollback=True):
                    raise PgCollectionException(
                        "The table for the {} layer {!r} already exists.".format(layer_type, layer_template.name))

                self._structure.insert(layer=layer_template, layer_type=layer_type, meta=meta, is_sparse=sparse)

                # B) create layer table and required indexes
                # The following logic is from former self._create_layer_table method
                if self._temporary:
                    temporary = SQL('TEMPORARY')
                else:
                    temporary = SQL('')
                
                if layer_type == 'fragmented':
                    layer_table = fragment_table_name(self.name, layer_template.name)
                else:
                    layer_table = layer_table_name(self.name, layer_template.name)

                # create layer table and index
                q = ('CREATE {temporary} TABLE {layer_identifier} ('
                     'id SERIAL PRIMARY KEY, '
                     '%(parent_col)s'
                     'text_id int NOT NULL, '
                     'data jsonb'
                     '%(meta_cols)s);')

                if (layer_type == 'fragmented'):
                    parent_col = "parent_id int NOT NULL,"
                else:
                    parent_col = ""

                if meta is not None:
                    cols = [Identifier(col).as_string(self.storage.conn) for col in meta.keys()]
                    types = [pg.pytype2dbtype[py_type] for py_type in meta.values()]
                    meta_cols = ", %s" % ",".join(["%s %s" % (c, d) for c, d in zip(cols, types)])
                else:
                    meta_cols = ""

                q %= {"parent_col": parent_col, "meta_cols": meta_cols}
                if layer_type == 'fragmented':
                    layer_identifier = pg.table_identifier(self.storage, fragment_table_name(self.name, layer_template.name))
                else:
                    layer_identifier = pg.table_identifier(self.storage, layer_table_name(self.name, layer_template.name))
                
                q = SQL(q).format(temporary=temporary, layer_identifier=layer_identifier)
                cur.execute(q)
                logger.debug(cur.query.decode())

                # Add comment to the layer table
                q = SQL("COMMENT ON TABLE {} IS {};").format(
                        layer_identifier,
                        Literal('created by {} on {}'.format(self.storage.user, time.asctime())))
                cur.execute(q)
                logger.debug(cur.query.decode())

                # create text_id index
                cur.execute(SQL(
                    "CREATE INDEX {index} ON {layer_table} (text_id);").format(
                    index=Identifier( get_index_name_hash('%s__text_id' % layer_table) ),
                    layer_table=layer_identifier))
                logger.debug(cur.query.decode())

            except Exception as layer_adding_error:
                conn.rollback()
                raise PgCollectionException("can't add layer {!r}".format(layer_template.name)) from layer_adding_error
            finally:
                if conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    conn.commit()

        logger.info('{} layer {!r} created from template'.format(layer_type, layer_template.name))
        
        # create jsonb index
        if create_index:
            self.create_layer_index(layer_template.name, index_type='data')


    def create_fragmented_layer(self, tagger=None, fragmenter:callable=None, layer_template:Layer=None, \
                                      data_iterator=None,  row_mapper=None,  create_index:bool=False, \
                                      ngram_index=None, meta: Sequence = None, progressbar: str = None, \
                                      query_length_limit: int = 5000000):
        """
        Creates fragmented layer table and fills with data.
        
        A fragmented layer is a layer that is composed of (sub)layers of 
        a parent layer, e.g. created by breaking one layer into multiple 
        sublayers. 
        While detached layer tables store zero to one layer instances per 
        Text object, fragmented layer tables can store more than one layer 
        instances per Text. 

        *Important:* You should use this method only after the insertion of 
        Text objects into the collection has been finished. Once you create 
        a fragmented layer, new Text objects cannot be inserted into the 
        collection.

        Args:
            tagger:  Union[Tagger, RelationTagger]
                tagger.get_layer_template method is called for creating the 
                template of the new layer. 
                tagger.make_layer method is called to create fragmented layer 
                instances during the data iteration. 
                Either tagger and fragmenter must be None or layer_template, 
                data_iterator and row_mapper must be None.
            fragmenter: callable
                if tagger is provided, then fragmenter is called to break layer 
                into list of (sub)layers. (sub)layers should specify 'parent_layer_id' 
                in their meta;
            layer_template: Layer
                Layer template from which the fragmented layer is added to the 
                structure of the collection. 
                Layer template is an empty layer that contains all the proper 
                attribute initializations. 
                If tagger and fragmenter are not provided, then this template is
                used for creating the structure of the fragmented layer. 
            data_iterator: iterator
                If tagger and fragmenter are not provided, then data_iterator should 
                be an iterable producing tuples (text_id, text, parent_layer_id, *payload), 
                where *payload is a variable number of values to be passed to the `row_mapper` 
                See method `PgCollection.select_raw`. 
                Otherwise (tagger is provided) data_iterator defaults to iterating 
                over the whole collection. 
            row_mapper: callable
                If tagger and fragmenter are not provided, this should be a function 
                that takes as input a full row produced by `data_iterator` and returns 
                a list of dictionaries with keys 'fragment' (Layer) and 'parent_id' 
                (int).
            meta: dict of str -> str
                Specifies table column names and data types for storing additional
                meta information. E.g. meta={"sum": "int", "average": "float"}.
                See `pytype2dbtype` in `pg_operations` for supported types.
            progressbar: str
                if 'notebook', display progressbar as a jupyter notebook widget
                if 'unicode', use unicode (smooth blocks) to fill the progressbar
                if 'ascii', use ASCII characters (1-9 #) to fill the progressbar
                else disable progressbar (default)
            query_length_limit: int
                soft approximate query length limit in unicode characters, can be exceeded 
                by the length of last buffer insert
            create_index:
                Whether to create an index on json column
            ngram_index: Dict[str, int]
                Optional. Specifies layer's attributes for which to create ngram index 
                columns. For instance, {'attr_a': 2} creates unigrams and bigrams index 
                column for 'attr_a', and {'attr_b': 3} creates unigrams, bigrams and 
                trigrams index column for 'attr_b'. If not specified, then no ngram index 
                columns are created for this layer. 
                (default: None).
        """
        # Check the configuration
        if not ((layer_template is None and data_iterator is None and row_mapper is None) is not (tagger is None and fragmenter is None)):
            raise PgCollectionException( \
               ('Either tagger ({}) and fragmenter ({}) must be specified, or '+\
                'layer_template ({}), data_iterator ({}) and row_mapper ({}) must be specified').format(tagger, fragmenter, \
                                                                            layer_template, data_iterator, row_mapper ) )
        layer_name = layer_template.name if layer_template is not None else tagger.output_layer
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist, can't create layer {!r}".format(
                                        self.name, layer_name))
        self.storage.raise_if_view_based('create_fragmented_layer')
        create_relation_layer = \
            isinstance(layer_template, RelationLayer) or isinstance(tagger, RelationTagger)
        if create_relation_layer and self.version < '4.0':
            raise PgCollectionException("Creating relation layers is not supported in collection version {!r}.".format(self.version))
        if create_relation_layer and ngram_index:
            raise NotImplementedError("Creating relation layers with ngram_index not implemented.")
        logger.info('collection: {!r}'.format(self.name))
        if self._is_empty:
            raise PgCollectionException("can't add fragmented layer {!r}, the collection is empty".format(layer_name))
        if self.has_layer(layer_name):
            exception = PgCollectionException("can't create layer {!r}, layer already exists".format(layer_name))
            logger.error(exception)
            raise exception
        if data_iterator is None:
            data_iterator = self.select(layers=tagger.input_layers, progressbar=progressbar)

        meta_columns = ()
        if meta is not None:
            meta_columns = tuple(meta)
        extra_columns = []
        if meta_columns:
            extra_columns.extend(meta_columns)
        columns = ["id", "parent_id", "text_id", "data"] + extra_columns

        # Add layer table and structure
        layer_template = layer_template if layer_template is not None else tagger.get_layer_template()
        self.add_layer(layer_template, layer_type='fragmented', meta=meta, create_index=create_index, sparse=False)

        no_errors = True
        conn = self.storage.conn
        with conn.cursor() as c:
            text_id = None
            ngram_index_buffered_inserter = None
            try:
                conn.commit()
                conn.autocommit = False
                fragment_id = 0
                fragment_table_id = layer_table_identifier(self.storage, self.name, layer_name, layer_type='fragmented')
                with BufferedTableInsert(conn, fragment_table_id, columns=columns, query_length_limit=query_length_limit) \
                                                                                as buffered_inserter:
                    for row in data_iterator:
                        text_id, text = row[0], row[1]
                        if tagger is not None:
                            for fragment in fragmenter(tagger.make_layer(text, status={})):
                                layer = fragment.layer
                                # TODO: how should we get parent_layer_id value here ?
                                # previous version did not assign parent_layer_id at all. 
                                # currently, we are trying to get parent_layer_id from layer's 
                                # meta, and if it is missing from there, we fall back to 
                                # text_id;
                                parent_layer_id = \
                                    layer.meta.get('parent_layer_id', text_id)
                                extra_data = []
                                if meta_columns:
                                    extra_data.extend( fragment.meta[k] for k in meta_columns )
                                assert isinstance(layer, Layer)
                                layer_json = layer_to_json(layer)
                                values = [fragment_id, parent_layer_id, text_id, layer_json] + extra_data
                                buffered_inserter.insert( values )
                                fragment_id += 1
                        else:
                            for record in row_mapper(row):
                                layer = record['fragment']
                                assert isinstance(layer, Layer)
                                layer_json = layer_to_json(layer)
                                parent_layer_id = record['parent_id']
                                extra_data = []
                                if meta_columns:
                                    extra_data.extend( layer.meta[k] for k in meta_columns )
                                values = [fragment_id, parent_layer_id, text_id, layer_json] + extra_data
                                buffered_inserter.insert( values )
                                fragment_id += 1
            except Exception as layer_creation_error:
                no_errors = False
                if text_id is not None:
                    layer_creation_error_msg = ('Layer creation failed at document with id {} '+\
                                                'due to an error: {}.').format(text_id, layer_creation_error)
                else:
                    layer_creation_error_msg = ('Layer creation failed due to an error: {}.'+\
                                                '').format(layer_creation_error)
                logger.error(layer_creation_error_msg)
                conn.rollback()
                raise
            finally:
                if ngram_index_buffered_inserter is not None:
                    ngram_index_buffered_inserter.close()
                if conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    conn.commit()

        if no_errors:
            logger.info('fragmented layer created: {!r}'.format(layer_name))
            logger.debug('inserted {!r} layers into {!r}.'.format(fragment_id, layer_name))

        if ngram_index is not None:
            # Add ngram index to the layer (recorded into separate table)
            self.create_layer_ngram_index(layer_name, ngram_index=ngram_index, overwrite=False, 
                                          create_ngram_index=False, progressbar=progressbar, 
                                          query_length_limit=query_length_limit)


    def create_layer(self, layer_template=None, data_iterator=None, row_mapper=None, tagger=None,
                     create_index=False, ngram_index=None, meta=None, progressbar=None,
                     query_length_limit=5000000, mode=None, sparse=False):
        """
        Creates a new detached layer to this collection.

        **Important:** You should use this method only after the insertion of Text objects into
        the collection has been finished. Once you create a detached layer, new Text objects
        cannot be inserted into the collection.

        Args:

            layer_template: Union[Layer, RelationLayer]
                Layer template from which the layer is added to the structure 
                of the collection. 
                Layer template is an empty layer that contains all the proper 
                attribute initializations. 
                If not provided, then `tagger` must be provided and the template 
                will be created via `tagger.get_layer_template`.
            data_iterator: iterator
                Iterator over Text collection which generates tuples (`text_id`, `text`).
                See method `PgCollection.select`.
            row_mapper: function
                For each record produced by `data_iterator` return a `RowMapperRecord` 
                object. `RowMapperRecord` specifies `layer` (the newly created layer) 
                and `meta` (dict with layer's metadata). 
            tagger: Union[Tagger, RelationTagger]
                tagger.get_layer_template method is called for creating the 
                template of the new layer. 
                tagger.make_layer method is called to create layer instances 
                during the data iteration. 
                Either tagger must be None or layer_template, data_iterator and 
                row_mapper must be None.
            create_index: bool
                Whether to create an index on json column
            ngram_index: Dict[str, int]
                Optional. Specifies layer's attributes for which to create an 
                ngram index columns. For instance, {'attr_a': 2} creates unigrams and 
                bigrams index column for 'attr_a', and {'attr_b': 3} creates unigrams, 
                bigrams and trigrams index column for 'attr_b'. If not specified, then 
                no ngram index columns are created for this layer. 
                (default: None).
            meta: dict of str -> str
                Specifies table column names and data types to create for storing additional
                meta information. E.g. meta={"sum": "int", "average": "float"}.
                See `pytype2dbtype` in `pg_operations` for supported types.
            progressbar: str
                if 'notebook', display progressbar as a jupyter notebook widget
                if 'unicode', use unicode (smooth blocks) to fill the progressbar
                if 'ascii', use ASCII characters (1-9 #) to fill the progressbar
                else disable progressbar (default)
            query_length_limit: int
                soft approximate query length limit in unicode characters, can be exceeded by the length of last buffer
                insert
            mode: str 
                Specifies how layer creation should handle existing layers. 
                Possible modes:
                * None / 'new' - creates a new layer. If the layer already exists in the collection, raises an exception.
                * 'append'     - appends to an existing layer; in the tagger mode, annotates only those documents that 
                                 are missing the layer. raises an exception if the collection does not have the layer; 
                                 Be aware: if you use `layer_template`, `data_iterator`, and `row_mapper` instead of 
                                 `tagger`, and you need to continue an interrupted layer creation, then you must modify 
                                 `data_iterator` in a way that existing layers will be skipped (e.g. add 
                                 `MissingLayerQuery(layer_name)` to the query). 
                * 'overwrite'  - deletes the old layer and creates a new layer in its place; 
                                 if the collection does not have the layer, then adds the new layer to the collection,
                                 and fills with data; 
                                 (!) Be careful: all detached layers that depend on the overwritten layer are also 
                                 deleted (without warning), and they are not created again.
            sparse: bool
                Whether the layer table is created as a sparse tabel which means that empty layers are not stored in
                the table. The layer search and iteration process is faster on sparse tables.
                Note that collection version 3.0 is required for sparse tables.
        """
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist, can't create layer".format(self.name))

        if sparse and self.version < '3.0':
            raise PgCollectionException("Sparse tables are not supported in collection version {!r}.".format(self.version))

        self.storage.raise_if_view_based('create_layer')

        assert (layer_template is None and data_iterator is None and row_mapper is None) is not (tagger is None),\
               'either tagger ({}) must be None or layer_template ({}), data_iterator ({}) and row_mapper ({}) must be None'.format(tagger, layer_template, data_iterator, row_mapper)

        create_relation_layer = \
            isinstance(layer_template, RelationLayer) or isinstance(tagger, RelationTagger)
        if create_relation_layer and self.version < '4.0':
            raise PgCollectionException("Creating relation layers is not supported in collection version {!r}.".format(self.version))
        if create_relation_layer and ngram_index:
            raise NotImplementedError("Creating relation layers with ngram_index not implemented.")

        mode = mode or 'new'
        # Check mode value
        if mode not in {'new', 'overwrite', 'append'}:
            raise ValueError(f'(!) Unexpected mode={mode!r}. Please use values "new", "overwrite" or "append".')

        def default_row_mapper(row):
            text_id, text = row[0], row[1]
            status = {}
            layer = tagger.make_layer(text=text, status=status)
            return RowMapperRecord(layer=layer, meta=status)

        layer_name = tagger.output_layer if tagger is not None else layer_template.name
        row_mapper = row_mapper or default_row_mapper

        missing_layer = layer_name if mode == 'append' else None
        if data_iterator is None:
            data_iterator = self.select(layers=tagger.input_layers, progressbar=progressbar,
                                        query=MissingLayerQuery(missing_layer=missing_layer) if missing_layer is not None else None)

        logger.info('collection: {!r}'.format(self.name))
        if self._is_empty:
            raise PgCollectionException("can't add detached layer {!r}, the collection is empty".format(layer_name))
        if self.has_layer(layer_name):
            if mode in ['overwrite', 'append']:
                # Check retagging status
                retagging_structure = self._structure.load_retagging_structure()
                affected_by_retagging = PgCollection._get_layers_affected_by_retagging(retagging_structure)
                if layer_name in affected_by_retagging:
                    status_msg = affected_by_retagging[layer_name]
                    raise PgCollectionException(f"{status_msg.capitalize()}, "+\
                                                f"cannot append or overwrite {layer_name!r}.")
            if mode == 'overwrite':
                logger.info("overwriting output layer: {!r}".format(layer_name))
                self.delete_layer(layer_name=layer_name, cascade=True)
            elif mode == 'append':
                # Check whether the sparse value matches with the structure
                struct_sparse = self.is_sparse(layer_name)
                if struct_sparse != sparse:
                    exception = PgCollectionException(f"can't append layer {layer_name!r}, inconsistent sparse values: "+\
                                                      f"collection structure defines sparse={struct_sparse}, while create_"+\
                                                      f"layer uses sparse={sparse}.")
                    logger.error(exception)
                    raise exception
                logger.info("appending existing layer: {!r}".format(layer_name))
            else:
                exception = PgCollectionException("can't create {!r} layer, the layer already exists".format(layer_name))
                logger.error(exception)
                raise exception
        else:
            if mode == 'append':
                exception = PgCollectionException("can't append layer {!r}, layer does not exist".format(layer_name))
                logger.error(exception)
                raise exception
            elif mode == 'new':
                logger.info('preparing to create a new layer: {!r}'.format(layer_name))
            elif mode == 'overwrite':
                logger.info('nothing to overwrite, preparing to create a new layer: {!r}'.format(layer_name))

        meta_columns = ()
        if meta is not None:
            meta_columns = tuple(meta)

        extra_columns = []
        if meta_columns:
            extra_columns.extend(meta_columns)

        # Add layer table and structure
        if mode in {'new', 'overwrite'}:
            layer_template = layer_template if layer_template is not None else tagger.get_layer_template()
            self.add_layer(layer_template, layer_type='detached', meta=meta, create_index=create_index, sparse=sparse)

        conn = self.storage.conn
        conn.commit()
        conn.autocommit = False

        no_errors = True
        with conn.cursor() as c:
            collection_text_id = None
            try:
                # insert data
                logger.info('inserting data into the {!r} layer table'.format(layer_name))
                with CollectionDetachedLayerInserter( self, layer_name, extra_columns=extra_columns, 
                                                      query_length_limit=query_length_limit,
                                                      sparse=sparse ) as buffered_inserter:

                    for row in data_iterator:
                        collection_text_id, text = row[0], row[1]

                        record = row_mapper(row)
                        layer = record.layer

                        extra_values = []
                        if meta_columns:
                            extra_values.extend(record.meta[k] for k in meta_columns)

                        buffered_inserter.insert(layer, collection_text_id, key=collection_text_id, extra_data=extra_values)

            except Exception as layer_creation_error:
                no_errors = False
                if collection_text_id is not None:
                    layer_creation_error_msg = ('Layer creation failed at document with id {} '+\
                                                'due to an error: {}.').format(collection_text_id, \
                                                                               layer_creation_error)
                else:
                    layer_creation_error_msg = ('Layer creation failed due to an error: {}.'+\
                                                '').format(layer_creation_error)
                logger.error(layer_creation_error_msg)
                conn.rollback()
                raise
            finally:
                if conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    conn.commit()
        
        if no_errors:
            logger.info('layer created: {!r}'.format(layer_name))

        if ngram_index is not None:
            # Add ngram index to the layer (recorded into separate table)
            self.create_layer_ngram_index(layer_name, ngram_index=ngram_index, 
                                          overwrite=(mode == 'overwrite'), 
                                          create_ngram_index=False, progressbar=progressbar, 
                                          query_length_limit=query_length_limit)

    def create_layer_block(self, tagger, block, data_iterator=None, meta=None, query_length_limit=5000000, mode=None):
        """Creates a layer block.
        
        Note: before the layer block can be created, the layer table must already exist.
        Use the method add_layer() to create an empty layer (table).

        **Important:** You should use this method only after the insertion of Text objects into
        the collection has been finished. Once you create a detached layer, new Text objects
        cannot be inserted into the collection.

        :param tagger: Union[Tagger, RelationTagger]
            tagger to be applied on collection's texts.
            Note: tagger's input_layers will be selected automatically, 
            but the collection must have all the input layers. 
        :param block: Tuple[int, int]
            pair of integers `(module, remainder)`. Only texts with `id % module = remainder` are tagged.
        :param data_iterator: iterator
            Optional: iterator over Texts of this collection which generates tuples (`text_id`, `text`).
            If not provided, then applies the block query over all texts of this collection. 
            See method `PgCollection.select`.
        :param meta: dict of str -> str
            Specifies table column names and data types to create for storing additional
            meta information. E.g. meta={"sum": "int", "average": "float"}.
            See `pytype2dbtype` in `pg_operations` for supported types.
        :param query_length_limit: int
            soft approximate query length limit in unicode characters, can be exceeded by the length of 
            last buffer insert
        :param mode: str 
            Specifies how layer creation should handle existing layers inside the block. 
            Possible modes:
            * None / 'new' - attempts to tag all texts inside the block 
                             (creates a new block);
            * 'append'     - finds untagged texts inside the block and only tags untagged texts;
                             (continues a block which tagging has not been finished)
        """
        mode = 'new' if mode is None else mode
        # Check mode value
        if mode not in {'new', 'append'}:
            raise ValueError(f'(!) Unexpected mode={mode!r}. Please use values "new" or "append".')

        layer_name = tagger.output_layer

        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist, can't create layer {!r}".format(
                self.name, layer_name))

        self.storage.raise_if_view_based('create_layer_block')

        meta_columns = ()
        if meta is not None:
            meta_columns = tuple(meta)

        logger.info('inserting data into the {!r} layer table block {}'.format(layer_name, block))

        # Attempt to load the structure
        if layer_name not in self._structure:
            self.refresh()
        if layer_name not in self._structure:
            # Note: at this point, the structure should already exist
            # ( created by add_layer(...) function )
            raise PgCollectionException(("Layer {!r} is missing from collection's structure. " + \
                                         "Use collection.add_layer(...) to update the structure " + \
                                         "before using this method.").format(layer_name))
        struct = self._structure[layer_name]
        if struct['layer_type'] != 'detached':
            raise PgCollectionException(("Wrong layer type: {!r}. This method can only be applied " + \
                                         "on 'detached' layers.").format(struct['layer_type']))
        layer_structure = (layer_name, struct['attributes'], struct['ambiguous'],
                           struct['parent'], struct['enveloping'])
        if 'span_names' in struct:
            layer_structure += ( struct['span_names'], )
        sparse = struct['sparse'] if 'sparse' in struct else False

        if data_iterator is not None:
            # Validate & extend input data_iterator
            if not isinstance(data_iterator, pg.PgSubCollection):
                raise TypeError( ('(!) Unexpected data_iterator type {!r}, '+
                                   'expected PgSubCollection.').format( type(data_iterator) ) )
            # Collection can only be self
            if data_iterator.collection != self:
                raise ValueError( "(!) wrong collection: data_iterator's collection should be "+\
                                  "this collection." )
            # Collect layers that should be added to selection
            add_selected_layers = []
            for required_layer in tagger.input_layers:
                if required_layer not in data_iterator.selected_layers:
                    if not self.has_layer( required_layer ):
                        raise PgCollectionException(("Tagger's input layer {!r} is missing from " +\
                                                     "this collection, cannot apply the tagger." +\
                                                     "").format(required_layer))
                    add_selected_layers.append( required_layer )
            # Extend data_iterator by new constraints and layers
            additional_constraint = pg.WhereClause(collection=self, query=pg.BlockQuery(*block))
            if mode.lower() == 'append':
                additional_constraint &= \
                    pg.WhereClause( collection=self, 
                                    query = MissingLayerQuery(missing_layer=tagger.output_layer))
            data_iterator = data_iterator.select( \
                additional_constraint=additional_constraint, 
                selected_layers=data_iterator.selected_layers + add_selected_layers)
        else:
            # Use default data_iterator
            block_query = pg.BlockQuery(*block)
            if mode.lower() == 'append':
                block_query &= MissingLayerQuery( missing_layer = tagger.output_layer )
            data_iterator = self.select(query=block_query, layers=tagger.input_layers)

        no_errors = True
        collection_text_id = None
        try:
            with CollectionDetachedLayerInserter( self, layer_name, extra_columns=meta_columns, 
                                                  query_length_limit=query_length_limit,
                                                  sparse=sparse) as buffered_inserter:

                for collection_text_id, text in data_iterator:
                    layer = tagger.make_layer(text=text, status=None)
                    # Check layer structure
                    layer_structure_from_tagger = (layer.name, layer.attributes, layer.ambiguous, 
                                                   layer.parent if isinstance(layer, Layer) else None, 
                                                   layer.enveloping)
                    if 'span_names' in struct:
                        layer_structure_from_tagger += \
                            ( (layer.span_names if isinstance(layer, RelationLayer) else None), )
                    assert len(layer_structure) == len(layer_structure_from_tagger)
                    if layer_structure != layer_structure_from_tagger:
                        no_errors = False
                        raise ValueError( ('(!) Mismatching layer structures: '+
                                           'structure in database: {!r} and '+
                                           'structure created by tagger: {!r}').format(layer_structure,
                                                                                       layer_structure_from_tagger) )

                    extra_values = []
                    if meta_columns:
                        extra_values.extend( [layer.meta[k] for k in meta_columns] )
                    
                    buffered_inserter.insert(layer, collection_text_id, key=collection_text_id, extra_data=extra_values)
        except Exception as layer_creation_error:
            no_errors = False
            if collection_text_id is not None:
                layer_creation_error_msg = ('Layer creation failed at document with id {} '+\
                                            'due to an error: {}.').format(collection_text_id, \
                                                                           layer_creation_error)
            else:
                layer_creation_error_msg = ('Layer creation failed due to an error: {}.'+\
                                            '').format(layer_creation_error)
            logger.error(layer_creation_error_msg)
            raise
        
        if no_errors:
            logger.info('block {} of {!r} layer created'.format(block, layer_name))


    def create_layers(self, tagger, mode=None, progressbar=None, sparse_layers=None, 
                            query_length_limit=5000000):
        """Creates multiple layers using the given multi-layer `tagger`.
        
        **Important:** You should use this method only after the insertion of Text objects into
        the collection has been finished. Once you create detached layers, new Text objects
        cannot be inserted into the collection anymore. 

        :param tagger: MultiLayerTagger
            multi-layer tagger to be applied on collection's texts. 
            Note: tagger's input_layers will be selected automatically, 
            but the collection must have all the input layers. 
        :param mode: str 
            Specifies how layer creation should handle existing layers. 
            Possible modes:
            * None / 'new' - creates new layers. If layers already exist in the collection, raises 
                             an exception. 
            * 'append'     - appends to existing layers; annotates only those documents that are 
                             missing **all output layers** of the multi-layer tagger. 
                             raises an exception if the collection does not have the corresponding 
                             layer tables;
            * 'overwrite'  - deletes old layers (layer tables) and creates new layers; 
                             if the collection does not have corresponding layer tables, then adds 
                             new layer tables to the collection, and fills with data;
                             (!) Be careful: all detached layers that depend on overwritten layers 
                             are also deleted (without warning), and they are not created again.
        :param progressbar: str
            if 'notebook', display progressbar as a jupyter notebook widget
            if 'unicode', use unicode (smooth blocks) to fill the progressbar
            if 'ascii', use ASCII characters (1-9 #) to fill the progressbar
            else disable progressbar (default)
        :param sparse_layers: List[str]
            List with names of multi-layer tagger's output layers which should be created 
            as sparse layers. The layer search and iteration process is faster on sparse 
            tables. Note that collection version 3.0 is required for sparse tables. 
        :param query_length_limit: int
            Soft approximate query length limit in unicode characters, can be exceeded by the length of 
            last buffer insert. Defaults to 5000000.
        """
        mode = mode or 'new'
        # Check mode value
        if mode not in {'new', 'overwrite', 'append'}:
            raise ValueError(f'(!) Unexpected mode={mode!r}. Please use values "new", "overwrite" or "append".')
        if not isinstance(tagger, MultiLayerTagger):
            raise PgCollectionException("tagger must be a MultiLayerTagger, not {!r}".format(type(tagger)))
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist, can't create layers {!r}".format(
                self.name, tagger.output_layers))
        self.storage.raise_if_view_based('create_layers')
        if sparse_layers and len(sparse_layers) > 0:
            if self.version < '3.0':
                raise PgCollectionException("Sparse tables are not supported in collection version {!r}.".format(self.version))
            for layer_name in sparse_layers:
                if layer_name not in tagger.output_layers:
                    raise ValueError(f"(!) Sparse layer {layer_name!r} is missing from tagger's "+
                                     f"output layers {tagger.output_layers}.")
        sparse_layers = set(sparse_layers) if sparse_layers is not None else set()
        # Check tagger's input_layers
        for required_layer in tagger.input_layers:
            if not self.has_layer( required_layer ):
                raise PgCollectionException(("Tagger's input layer {!r} is missing from " +\
                                             "this collection, cannot apply the tagger." +\
                                             "").format(required_layer))

        missing_layers_query = None
        if mode == 'append':
            # In case of 'append' mode, construct missing layers query
            for layer_name in tagger.output_layers:
                q = MissingLayerQuery(missing_layer=layer_name)
                if missing_layers_query is None:
                    missing_layers_query = q
                else: 
                    missing_layers_query &= q
        # Create default data_iterator
        data_iterator = self.select(layers=tagger.input_layers, 
                                    progressbar=progressbar, 
                                    query=missing_layers_query)
        logger.info('collection: {!r}'.format(self.name))
        if self._is_empty:
            raise PgCollectionException("can't add detached layers {!r}, the collection is empty".format(tagger.output_layers))
        # Record a snapshot of current status / existing layers
        existing_layers = []
        for layer_name in tagger.output_layers:
            if self.has_layer(layer_name):
                existing_layers.append(layer_name)
        # Validate output layers according to the mode.
        # In case of overwrite mode, remove old layer tables
        deletable_layers = []
        retagging_structure = self._structure.load_retagging_structure()
        affected_by_retagging = PgCollection._get_layers_affected_by_retagging(retagging_structure)
        for layer_name in tagger.output_layers:
            if layer_name in existing_layers:
                if mode in ['overwrite', 'append']:
                    # Check retagging status
                    if layer_name in affected_by_retagging:
                        status_msg = affected_by_retagging[layer_name]
                        raise PgCollectionException(f"{status_msg.capitalize()}, "+\
                                                    f"cannot append or overwrite {layer_name!r}. ")
                if mode == 'overwrite':
                    logger.info("overwriting output layer: {!r}".format(layer_name))
                    # Postpone layer deletion until all layers have been checked
                    deletable_layers.append(layer_name) 
                elif mode == 'append':
                    # Check whether the sparse value matches with the structure
                    struct_sparse = self.is_sparse(layer_name)
                    if (struct_sparse and layer_name not in sparse_layers) or \
                       (not struct_sparse and layer_name in sparse_layers):
                        exception = PgCollectionException(f"can't append layer {layer_name!r}, inconsistent sparse values: "+\
                                                          f"collection structure defines sparse={struct_sparse} for {layer_name!r}, "+\
                                                          f"while create_layers uses sparse_layers={sparse_layers!r}.")
                        logger.error(exception)
                        raise exception
                    logger.info("appending existing layer: {!r}".format(layer_name))
                else:
                    exception = PgCollectionException("can't create {!r} layer, the layer already exists".format(layer_name))
                    logger.error(exception)
                    raise exception
            else:
                if mode == 'append':
                    exception = PgCollectionException("can't append layer {!r}, layer does not exist".format(layer_name))
                    logger.error(exception)
                    raise exception
                elif mode == 'new':
                    logger.info('preparing to create a new layer: {!r}'.format(layer_name))
                elif mode == 'overwrite':
                    logger.info('nothing to overwrite, preparing to create a new layer: {!r}'.format(layer_name))
        if deletable_layers:
            for layer_name in deletable_layers:
                if self.has_layer(layer_name): # Be aware of the previous cascaded deletion
                    self.delete_layer(layer_name=layer_name, cascade=True)
        # Add layer table and structure
        if mode in {'new', 'overwrite'}:
            layer_templates = tagger.get_layer_templates()
            for layer_name, layer_template in (tagger.get_layer_templates()).items():
                self.add_layer(layer_template, 
                               layer_type='detached', 
                               sparse=layer_name in sparse_layers)

        conn = self.storage.conn
        conn.commit()
        conn.autocommit = False

        no_errors = True
        with conn.cursor() as c:
            collection_text_id = None
            last_inserted_layer = None
            try:
                # insert data
                logger.info('inserting data into {!r} layer tables'.format(tagger.output_layers))
                with CollectionMultiLayerInserter( self, 
                                                   tagger.output_layers, 
                                                   sparse_layers=list(sparse_layers), 
                                                   query_length_limit=query_length_limit ) as buffered_inserter:
                    for row in data_iterator:
                        collection_text_id, text = row[0], row[1]
                        layers_dict = tagger.make_layers(text=text, status=None)
                        for (layer_name, layer) in layers_dict.items():
                            buffered_inserter.insert(layer, collection_text_id, key=collection_text_id)
                            last_inserted_layer = layer_name
            except Exception as layer_creation_error:
                no_errors = False
                if collection_text_id is not None:
                    layer_creation_error_msg = ('Layer creation failed at document with id {} '+\
                                                'due to an error: {}.').format(collection_text_id, \
                                                                               layer_creation_error)
                else:
                    layer_creation_error_msg = ('Layer creation failed due to an error: {}.'+\
                                                '').format(layer_creation_error)
                logger.error(layer_creation_error_msg)
                conn.rollback()
                raise
            finally:
                if conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    conn.commit()
            
        if no_errors:
            logger.info('{!r} layers created'.format(tagger.output_layers))

    def create_layers_block(self, tagger, block, data_iterator=None, query_length_limit=5000000, mode=None):
        """Creates a block of multiple layers using the given multi-layer `tagger`.
        
        Note: before layers can be created, corresponding layer tables must already exist. 
        Use the method add_layer() for creating empty layer tables beforehand. 

        **Important:** You should use this method only after the insertion of Text objects 
        into the collection has been finished. Once you create detached layers, new Text objects 
        cannot be inserted into the collection.

        :param tagger: MultiLayerTagger
            multi-layer tagger to be applied on collection's texts. 
            Note: tagger's input_layers will be selected automatically, 
            but the collection must have all the input layers. 
        :param block: Tuple[int, int]
            pair of integers `(module, remainder)`. Only texts with `id % module = remainder` are tagged.
        :param data_iterator: iterator
            Optional: iterator over Texts of this collection which generates tuples (`text_id`, `text`).
            If not provided, then applies the block query over all texts of this collection. 
            See method `PgCollection.select`.
        :param query_length_limit: int
            soft approximate query length limit in unicode characters, can be exceeded by the length of 
            last buffer insert
        :param mode: str 
            Specifies how layer creation should handle existing layers inside the block. 
            Possible modes:
            * None / 'new' - attempts to tag all texts inside the block (creates a new block);
            * 'append'     - finds untagged texts inside the block and only tags untagged texts. 
                             untagged documents are those which are missing **all output layers** 
                             of the multi-layer tagger. 
                             (continues a block which tagging has not been finished)
        """
        mode = 'new' if mode is None else mode
        # Check mode value
        if mode not in {'new', 'append'}:
            raise ValueError(f'(!) Unexpected mode={mode!r}. Please use values "new" or "append".')
        if not isinstance(tagger, MultiLayerTagger):
            raise PgCollectionException("tagger must be a MultiLayerTagger, not {!r}".format(type(tagger)))
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist, can't create layer {!r}".format(
                self.name, layer_name))
        self.storage.raise_if_view_based('create_layers_block')
        # Check tagger's input_layers
        for required_layer in tagger.input_layers:
            if not self.has_layer( required_layer ):
                raise PgCollectionException(("Tagger's input layer {!r} is missing from " +\
                                             "this collection, cannot apply the tagger." +\
                                             "").format(required_layer))
        # Collect information about creatable layer structure 
        sparse_layers = set()
        layer_structures = dict()
        for layer_name in tagger.output_layers:
            if layer_name not in self._structure:
                self.refresh()
            if layer_name not in self._structure:
                # Note: at this point, the structure should already exist
                # ( created by add_layer(...) function )
                raise PgCollectionException(("Layer {!r} is missing from collection's structure. " + \
                                             "Use collection.add_layer(...) to update the structure " + \
                                             "before using this method.").format(layer_name))
            struct = self._structure[layer_name]
            if struct['layer_type'] != 'detached':
                raise PgCollectionException(("Wrong layer type {!r} for {!r}. This method can only be " + \
                                             "applied on 'detached' layers.").format(struct['layer_type'],\
                                                                                     layer_name))
            current_layer_structure = (layer_name, struct['attributes'], struct['ambiguous'],
                                       struct['parent'], struct['enveloping'])
            if 'span_names' in struct:
                current_layer_structure += ( struct['span_names'], )
            layer_structures[layer_name] = current_layer_structure
            sparse = struct['sparse'] if 'sparse' in struct else False
            if sparse:
                sparse_layers.add(layer_name)
        # In case of 'append' mode, construct missing layers query
        missing_layers_query = None
        if mode == 'append':
            for layer_name in tagger.output_layers:
                q = MissingLayerQuery(missing_layer=layer_name)
                if missing_layers_query is None:
                    missing_layers_query = q
                else: 
                    missing_layers_query &= q
        # Prepare block query
        block_query = pg.BlockQuery(*block)
        
        if data_iterator is not None:
            # Validate & extend input data_iterator
            if not isinstance(data_iterator, pg.PgSubCollection):
                raise TypeError( ('(!) Unexpected data_iterator type {!r}, '+
                                   'expected PgSubCollection.').format( type(data_iterator) ) )
            # Collection can only be self
            if data_iterator.collection != self:
                raise ValueError( "(!) wrong collection: data_iterator's collection should be "+\
                                  "this collection." )
            # Collect layers that should be added to selection
            add_selected_layers = []
            for required_layer in tagger.input_layers:
                if required_layer not in data_iterator.selected_layers:
                    assert self.has_layer( required_layer )
                    add_selected_layers.append( required_layer )
            # Extend data_iterator by new constraints and layers
            additional_constraint = pg.WhereClause(collection=self, query=block_query)
            if mode == 'append':
                additional_constraint &= \
                    pg.WhereClause( collection=self, 
                                    query=missing_layers_query )
            data_iterator = data_iterator.select( \
                additional_constraint=additional_constraint, 
                selected_layers=data_iterator.selected_layers + add_selected_layers)
        else:
            # Use default data_iterator
            if mode.lower() == 'append':
                block_query &= missing_layers_query
            data_iterator = self.select(query=block_query, layers=tagger.input_layers)

        no_errors = True
        collection_text_id = None
        try:
            with CollectionMultiLayerInserter( self, 
                                               tagger.output_layers, 
                                               sparse_layers=list(sparse_layers),
                                               query_length_limit=query_length_limit ) as buffered_inserter:

                for collection_text_id, text in data_iterator:
                    layers_dict = tagger.make_layers(text=text, status=None)
                    for (layer_name, layer) in layers_dict.items():
                        # Check layer structure
                        layer_structure_from_tagger = (layer.name, layer.attributes, layer.ambiguous, 
                                                       layer.parent if isinstance(layer, Layer) else None, 
                                                       layer.enveloping)
                        if 'span_names' in struct:
                            layer_structure_from_tagger += \
                                ( (layer.span_names if isinstance(layer, RelationLayer) else None), )
                        assert len(layer_structures[layer_name]) == len(layer_structure_from_tagger)
                        if layer_structures[layer_name] != layer_structure_from_tagger:
                            no_errors = False
                            raise ValueError( ('(!) Mismatching layer {!r} structures: '+
                                               'structure in database: {!r} and '+
                                               'structure created by tagger: {!r}').format(layer_name, 
                                                                                           layer_structures[layer_name], 
                                                                                           layer_structure_from_tagger) )
                        
                        buffered_inserter.insert(layer, collection_text_id, key=collection_text_id)

        except Exception as layer_creation_error:
            no_errors = False
            if collection_text_id is not None:
                layer_creation_error_msg = ('Layer creation failed at document with id {} '+\
                                            'due to an error: {}.').format(collection_text_id, \
                                                                           layer_creation_error)
            else:
                layer_creation_error_msg = ('Layer creation failed due to an error: {}.'+\
                                            '').format(layer_creation_error)
            logger.error(layer_creation_error_msg)
            raise
        
        if no_errors:
            logger.info('block {} of {!r} layers created'.format(block, tagger.output_layers))

    # =================================================
    #   Creating N-gram index for a layer              
    # =================================================

    def create_layer_ngram_index(self, layer_name: str, ngram_index: Dict[str, int], overwrite: bool=False, 
                                       create_ngram_index: bool=False, progressbar: str=None, 
                                       query_length_limit: int=5000000) -> None:
        """
        Creates layer ngram index for an existing detached or fragmented layer of this 
        collection, and fills the index with ngram fingerprints of the layer's data. 
        The ngram index speeds up search of element combinations. This is useful when 
        one uses phrase grammars.
        
        Use this method to add ngram index to a layer that already contains data, e.g. 
        after the layer has been created, retagged (retagging deletes the old ngram index), 
        or after the layer has been created block-wise via collection.create_layer_block(...). 
        
        Ngram fingerprints are created in the following way: 
        * for a detached layer, there will be one row per each Text object of the 
          collection (sparse layers also get rows for Text objects with empty layers); 
        * for a fragmented layer, there will be one row per each fragment of the layer; 
        
        Note: you should not add new data to the layer while the ngram index is being 
        created, as the new data may not get indexed. If the creation of the index fails, 
        the partially filled ngram index table is removed. 
        
        Args:
            layer_name: str
                A name of detached or fragmented layer for which ngram index is created. 
                The layer must exist in the collection. 
            ngram_index: Dict[str, int]
                Specifies layer's attributes for which to create ngram index, along with 
                the maximum lengths of the corresponding ngrams. 
                For instance, {'attr_a': 2} creates unigrams and bigrams index column for 
                'attr_a', and {'attr_b': 3} creates unigrams, bigrams and trigrams index 
                column for 'attr_b'. 
            overwrite: bool
                Whether an existing layer ngram index table will be deleted before creating 
                a new table. If not set and there is an existing layer ngram index for this 
                layer, then an exception will be raised.
                Default: False.
            create_ngram_index: bool
                Whether to create an array (gin) index over the ngram index columns after 
                the ngram index table has been filled. 
                Default: False.
            progressbar: str
                if 'notebook', display progressbar as a jupyter notebook widget
                if 'unicode', use unicode (smooth blocks) to fill the progressbar
                if 'ascii', use ASCII characters (1-9 #) to fill the progressbar
                else disable progressbar (default). 
                Note: only used with detached layers. 
            query_length_limit: int
                soft approximate query length limit in unicode characters, can be exceeded 
                by the length of last buffer insert
        """
        # ===================================
        #  validate layer ngram index args   
        # ===================================
        if not self.exists():
            raise PgCollectionException('collection {!r} does not exist'.format(self.name))
        self.storage.raise_if_view_based('create_layer_ngram_index')
        if layer_name is None:
            raise ValueError("(!) layer_name must be specified.")
        if ngram_index is None:
            raise ValueError("(!) ngram_index must be specified.")
        elif not isinstance(ngram_index, dict) or (isinstance(ngram_index, dict) and \
           not all(isinstance(k, str) and isinstance(v, int) for k,v in ngram_index.items())):
            raise ValueError(f"(!) ngram_index must be Dict[str, int], not {type(ngram_index)}.")
        if len(ngram_index.keys()) == 0:
            raise ValueError(f"(!) ngram_index cannot be empty.")
        for k in ngram_index.keys():
            if k.lower() in ['id', 'text_id', 'parent_id', 'ngram_index=']:
                raise ValueError(f"(!) ngram_index cannot contain key {k!r}, as it overlaps with "+
                                 "a structural column of the table.")
        # Attempt to load the structure
        if layer_name not in self._structure:
            self.refresh()
        if layer_name not in self._structure:
            # Note: at this point, the structure should already exist
            # ( created by add_layer(...) function )
            raise PgCollectionException(("Layer {!r} is missing from collection's structure. " + \
                                         "Use collection.add_layer(...) to update the structure " + \
                                         "before using this method.").format(layer_name))
        if self.is_relation_layer(layer_name):
            raise NotImplementedError(f'cannot add ngram index to the relation layer {layer_name!r}.')
        layer_struct = self._structure[layer_name]
        layer_type = layer_struct.get('layer_type')
        if layer_type not in ['fragmented', 'detached']: 
            raise NotImplementedError(f'cannot add ngram index to the {layer_type} layer {layer_name!r}.')
        # Validate the structure
        for attr in ngram_index.keys():
            if attr not in layer_struct['attributes']:
                raise PgCollectionException(f"Cannot add ngram index: layer {layer_name!r} does not have "+\
                                            f"attribute {attr!r}. "+\
                                            f"Existing attributes: {layer_struct['attributes']!r}.")
        retagging_structure = self._structure.load_retagging_structure()
        if layer_name in retagging_structure:
            raise PgCollectionException(f"Layer {layer_name!r} is currently being retagged, cannot "+\
                                         "create ngram index. Finish or abort retagging first, then "+\
                                         "create ngram index.")
        # ====================================
        #  handle existing layer ngram index  
        # ====================================
        if self.has_ngram_index(layer_name):
            if not overwrite:
                raise PgCollectionException(f"Layer {layer_name!r} already has layer ngram index. " +\
                                            "If you want to delete the old ngram index and " +\
                                            "start a new one, then set overwrite=True. ")
            else:
                drop_layer_ngrams_table(self.storage, self.name, layer_name)
                logger.info('overwrite mode: deleted existing layer ngrams table.')
        # ====================================
        #  create layer ngram index table     
        # ====================================
        ngram_index_keys = tuple(ngram_index.keys())
        ngram_table_id = layer_ngrams_table_identifier(self.storage, self.name, layer_name)
        conn = self.storage.conn
        conn.commit()
        conn.autocommit = False
        with conn.cursor() as cur:
            try:
                # create layer ngrams index table
                q = ('CREATE TABLE {layer_ngrams_identifier} ('
                     'id SERIAL PRIMARY KEY, '
                     '%(parent_col)s'
                     'text_id int NOT NULL '
                     '%(ngram_cols)s);')
                ngram_cols = ", %s" % ",".join(["%s text[]" % Identifier(column).as_string(self.storage.conn)
                                                              for column in ngram_index_keys])
                if (layer_type == 'fragmented'):
                    parent_col = "parent_id int NOT NULL,"
                else:
                    parent_col = ""
                q %= {"parent_col": parent_col, "ngram_cols": ngram_cols}

                q = SQL(q).format(layer_ngrams_identifier=ngram_table_id)
                cur.execute(q)
                logger.debug(cur.query.decode())

                # Create ngram_index json key
                json_key_str = f'ngram_index='+\
                    PgCollection._convert_ngram_index_to_json_string(ngram_index, 
                                                     ordered_attribs=ngram_index_keys)

                # Add comment to the layer table
                q = SQL("COMMENT ON TABLE {} IS {};").format(
                        ngram_table_id,
                        Literal('created by {} on {} | {}'.format(self.storage.user, 
                                                                  time.asctime(), 
                                                                  json_key_str)))
                cur.execute(q)
                logger.debug(cur.query.decode())
                
                # create text_id index
                layer_table = layer_ngrams_table_name(self.name, layer_name)
                cur.execute(SQL(
                    "CREATE INDEX {index} ON {layer_table} (text_id);").format(
                    index=Identifier( get_index_name_hash('%s__text_id' % layer_table) ),
                    layer_table=ngram_table_id))
                logger.debug(cur.query.decode())

            except Exception as table_creation_error:
                conn.rollback()
                raise PgCollectionException("can't add ngram index table to layer {!r}".format(layer_name)) from table_creation_error
            finally:
                if conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    conn.commit()
        # ====================================
        #  fill layer ngram index table       
        # ====================================
        conn = self.storage.conn
        conn.commit()
        conn.autocommit = False
        text_id = None
        rows_count = 0
        try:
            if layer_type == 'detached':
                # Iterate over Text objects with the layer (in the same way as in create_layer). 
                # Note: for a sparse layer, Text objects without layer rows are also yielded 
                # (with empty layers), and they will get rows with empty ngram fingerprints.
                ngram_columns = ('id', 'text_id') + ngram_index_keys
                data_iterator = self.select(layers=[layer_name], progressbar=progressbar)
                with BufferedTableInsert(conn, ngram_table_id, columns=ngram_columns, 
                                         query_length_limit=query_length_limit) as ngram_inserter:
                    for text_id, text in data_iterator:
                        layer = text[layer_name]
                        ngram_values = [text_id, text_id]
                        ngram_values.extend([create_ngram_fingerprint_index(layer=layer,
                                                                            attribute=attr,
                                                                            n=ngram_index[attr])
                                                               for attr in ngram_index_keys])
                        ngram_inserter.insert( ngram_values )
                        rows_count += 1
            else:
                # Iterate over fragments (in the same way as fragments are loaded in 
                # PgSubCollectionFragments): fragment layers are created without Text objects
                ngram_columns = ('id', 'parent_id', 'text_id') + ngram_index_keys
                fragment_table_id = layer_table_identifier(self.storage, self.name, layer_name, 
                                                           layer_type='fragmented')
                with conn.cursor('create_ngram_index_read', withhold=True) as read_cursor:
                    read_cursor.itersize = 1000
                    read_cursor.execute(SQL('SELECT id, parent_id, text_id, data FROM {} ORDER BY id').format(
                                        fragment_table_id))
                    with BufferedTableInsert(conn, ngram_table_id, columns=ngram_columns, 
                                             query_length_limit=query_length_limit) as ngram_inserter:
                        for fragment_id, parent_id, text_id, fragment_dict in read_cursor:
                            layer = dict_to_layer(fragment_dict)
                            ngram_values = [fragment_id, parent_id, text_id]
                            ngram_values.extend([create_ngram_fingerprint_index(layer=layer,
                                                                                attribute=attr,
                                                                                n=ngram_index[attr])
                                                                   for attr in ngram_index_keys])
                            ngram_inserter.insert( ngram_values )
                            rows_count += 1
        except Exception as ngram_index_error:
            if text_id is not None:
                ngram_index_error_msg = ('Creating ngram index failed at document with id {} '+\
                                         'due to an error: {}.').format(text_id, ngram_index_error)
            else:
                ngram_index_error_msg = ('Creating ngram index failed due to an error: {}.'+\
                                         '').format(ngram_index_error)
            logger.error(ngram_index_error_msg)
            conn.rollback()
            # Remove the partially filled ngram index table
            drop_layer_ngrams_table(self.storage, self.name, layer_name)
            raise
        finally:
            if conn.status == STATUS_BEGIN:
                # no exception, transaction in progress
                conn.commit()
        logger.info('{!r} ngram index table created and filled with {} rows.'.format(layer_name, rows_count))
        # create ngram array index
        if create_ngram_index:
            self.create_layer_index(layer_name, index_type='ngram_index', ngram_index=ngram_index)

    @staticmethod
    def _convert_ngram_index_to_json_string(ngram_index: Dict[str, int], ordered_attribs=None):
        """Converts ngram_index to (unicode) json string that can be saved into database."""
        assert ordered_attribs is None or set(ordered_attribs) == set(ngram_index.keys())
        ordered = {k: ngram_index[k] for k in ordered_attribs} if ordered_attribs is not None else ngram_index
        return json.dumps(ordered, ensure_ascii=False)

    @staticmethod
    def _restore_ngram_index_from_json_string(string_containing_index: str, infix='ngram_index='):
        '''Attempts to parse json format ngram_index from the given `string_containing_index`. 
           Note that the `string_containing_index` itself may not be fully json, but it should 
           contain a json format ngram index that is following the substring `infix` (if the 
           substring `infix` is missing, then ngram index won't be parsed). 
           Returns parsed ngram index as a dict or, None if the ngram index could not be found 
           (or parsed) from the `string_containing_index`. 
        '''
        assert isinstance( infix, str )
        PAIR_RE = re.compile(r'"((?:[^"\\]|\\.)*)"\s*:\s*(\d+)')
        start_index = string_containing_index.find( infix )
        if start_index > -1:
            index_substring = string_containing_index[start_index:]
            return { json.loads(f'"{key}"'): int(value)   # decode escapes in the key
                     for key, value in PAIR_RE.findall(index_substring) }
        else:
            return None

    def get_layer_ngram_index_dict(self, layer_name: str, omit_commit: bool=False) -> Optional[Dict[str, int]]:
        '''Returns dictionary describing ngram index of the given layer. 
           Ngram index dict specifies layer's attributes which have been indexed in the layer ngram 
           table, along with the maximum lengths of the corresponding ngrams. 
           Note that ngram_index information is saved as a comment of the layer ngram index table since 
           estnltk's version 1.7.6, and this information was not recorded in earlier versions. 
           Raises an exception if the layer or its ngram index does not exist, and returns None, if 
           the layer ngram index information could not be read from the comment of the layer ngram 
           index table.
        '''
        from estnltk.storage.postgres.pg_operations import get_table_comment
        if not self.has_ngram_index(layer_name):
            raise PgCollectionException(f"Layer {layer_name!r} does not have layer ngram index.")
        ngram_table = layer_ngrams_table_name(self.name, layer_name)
        table_comment = get_table_comment(self.storage, ngram_table, omit_commit=omit_commit)
        if table_comment is None:
            # No comment on this layer ngram table
            return None
        return PgCollection._restore_ngram_index_from_json_string(table_comment, infix='ngram_index=')

    # =================================================
    #   Layer retagging (changing existing layers)
    # =================================================
    #
    #  Retagging workflow:
    #   1) start_retagging(...) validates conditions, registers the retagging
    #      in the retagged structure table ({collection}__retagged), and creates
    #      an empty retagged layer table ({collection}__{layer}__retag);
    #   2) retag_layer_block(...) (one or more parallel workers) applies the
    #      retagger on the old layer and writes results into the retagged
    #      layer table. Every processed Text gets a row in the retagged layer
    #      table (for sparse layers, empty layers are written as data = NULL);
    #   3) finish_retagging(...) checks that all Texts have been processed,
    #      swaps the retagged layer table with the old layer table, drops the
    #      old table, updates the structure and (if required) creates indexes.
    #      retag_layer_block(...) calls it automatically once it detects that
    #      all blocks have been completed;
    #  retag_layer(...) performs all of the steps using a single worker.
    #  abort_retagging(...) discards a retagging in progress.
    #

    def _check_retagging_preconditions(self, retagger, method_name: str) -> str:
        """Checks the general preconditions of retagging. Returns name of the retagged layer."""
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist, can't retag".format(self.name))
        self.storage.raise_if_view_based(method_name)
        if self._temporary or self.storage.temporary:
            raise NotImplementedError("(!) Retagging is not supported for temporary collections / storages.")
        if self.version < '4.0':
            raise PgCollectionException( ("Retagging layers is not supported in collection version {!r}. "+\
                                          "Version 4.0+ is required.").format(self.version) )
        if not isinstance(retagger, Retagger):
            raise TypeError("(!) Expected an instance of Retagger, not {!r}.".format(type(retagger)))
        layer_name = retagger.output_layer
        if layer_name not in retagger.input_layers:
            # Retagger.change_layer(...) only passes input_layers to _change_layer(...)
            raise ValueError( ("(!) Retagger's output_layer {!r} must also be listed among its "+\
                               "input_layers {!r}.").format(layer_name, retagger.input_layers) )
        return layer_name

    def _validate_retaggable_layer(self, retagger, retagging_structure: dict, retagged_table_exists: bool):
        """Validates that retagger's output layer can be retagged.
           Uses the current (already loaded) structure, does not commit.
        """
        layer_name = retagger.output_layer
        if layer_name not in self._structure:
            raise PgCollectionException("collection {!r} does not have layer {!r}, can't retag".format(self.name, layer_name))
        layer_type = self._structure[layer_name]['layer_type']
        if layer_type != 'detached':
            raise PgCollectionException( ("Cannot retag {} layer {!r}: only detached layers "+\
                                          "can be retagged.").format(layer_type, layer_name) )
        for input_layer in retagger.input_layers:
            if input_layer not in self._structure:
                raise PgCollectionException( ("Retagger's input layer {!r} is missing from this collection, "+\
                                              "cannot apply the retagger.").format(input_layer) )
            if input_layer != layer_name and input_layer in retagging_structure:
                raise PgCollectionException( ("Retagger's input layer {!r} is currently being retagged. "+\
                                              "Finish retagging of {!r} before retagging {!r}.").format(input_layer,
                                                                                                        input_layer,
                                                                                                        layer_name) )
        dependents = [other for other, struct in self._structure.structure.items() if \
                      other != layer_name and layer_name in (struct['parent'], struct['enveloping'])]
        if dependents:
            raise PgCollectionException( ("Cannot retag layer {!r}: there are dependent layers {!r}. "+\
                                          "Retagging of layers with dependent layers is not supported.").format(layer_name,
                                                                                                               dependents) )
        if layer_name in retagging_structure:
            raise PgCollectionException( ("Layer {!r} is already being retagged. Use retag_layer_block(...) "+\
                                          "or retag_layer(..., mode='append') to continue the retagging, "+\
                                          "or abort_retagging(...) to discard it.").format(layer_name) )
        if retagged_table_exists:
            raise PgCollectionException( ("Retagged layer table of {!r} already exists although the layer is not "+\
                                          "registered as being retagged. Use abort_retagging(...) to remove "+\
                                          "the table.").format(layer_name) )

    def _layer_template_from_structure(self, layer_name: str):
        """Builds an empty layer template based on the information in the structure table."""
        struct = self._structure[layer_name]
        if struct.get('layer_template_dict') is not None:
            # sparse layers have the full template stored
            return dict_to_layer(struct['layer_template_dict'])
        if struct.get('relation_layer', False):
            kwargs = {}
            if struct['serialisation_module'] is not None:
                kwargs['serialisation_module'] = struct['serialisation_module']
            return RelationLayer(name=layer_name,
                                 span_names=struct['span_names'],
                                 attributes=struct['attributes'],
                                 enveloping=struct['enveloping'],
                                 ambiguous=struct['ambiguous'],
                                 **kwargs)
        return Layer(name=layer_name,
                     attributes=struct['attributes'],
                     parent=struct['parent'],
                     enveloping=struct['enveloping'],
                     ambiguous=struct['ambiguous'],
                     serialisation_module=struct['serialisation_module'])

    def _make_retagged_layer_template(self, retagger):
        """Derives a template of the retagged layer: builds templates of all retagger's input
           layers (and their ancestors) based on the structure table, creates a mock-up Text
           with these layer templates, and passes it through the retagger.
           This is an approximation: it works for retaggers that set up the layer structure
           (e.g. add / remove attributes) regardless of the content of the layer.
        """
        from estnltk.text import Text
        mock_text = Text('')
        for layer in self.dependent_layers(retagger.input_layers):
            mock_text.add_layer( self._layer_template_from_structure(layer) )
        try:
            retagger.change_layer(mock_text, {layer: mock_text[layer] for layer in retagger.input_layers})
        except Exception as template_error:
            raise PgCollectionException( ("Unable to derive the template of the retagged layer {!r}: retagger {!r} "+\
                                          "failed on a mock-up Text with empty layers. Please provide the template "+\
                                          "via the layer_template argument.").format(retagger.output_layer,
                                                                                     retagger.__class__.__name__) ) from template_error
        return mock_text[retagger.output_layer]

    def _validate_retagged_layer_template(self, retagger, layer_template, retagging_structure):
        """Validates the template of the retagged layer against the retagger and the old structure.
           Note: retagging can change ambiguous, parent and enveloping attributes of the layer to 
           different values than in the old structure. 
        """
        layer_name = retagger.output_layer
        if not isinstance(layer_template, (Layer, RelationLayer)):
            raise TypeError('(!) layer_template must be an instance of Layer or RelationLayer, '+\
                            'not {!r}'.format(type(layer_template)))
        if layer_template.name != layer_name:
            raise ValueError( "(!) layer_template's name {!r} differs from retagger's output_layer {!r}.".format(
                              layer_template.name, layer_name) )
        if tuple(layer_template.attributes) != tuple(retagger.output_attributes):
            raise ValueError( ("(!) Attributes of the retagged layer template {!r} differ from retagger's "+\
                               "output_attributes {!r}. If the derived template is incorrect, please provide "+\
                               "the correct template via the layer_template argument.").format(
                               tuple(layer_template.attributes), tuple(retagger.output_attributes)) )
        old_struct = self._structure[layer_name]
        is_relation_layer = isinstance(layer_template, RelationLayer)
        if is_relation_layer != old_struct.get('relation_layer', False):
            raise ValueError( "(!) Retagging cannot change the type of the layer {!r} (span layer vs relation layer).".format(layer_name) )
        if is_relation_layer and tuple(layer_template.span_names) != tuple(old_struct['span_names']):
            raise ValueError( ("(!) Retagging cannot change span_names of the relation layer {!r}: "+\
                               "{!r} vs {!r}.").format(layer_name, tuple(layer_template.span_names),
                                                       tuple(old_struct['span_names'])) )
        affected_by_retagging = PgCollection._get_layers_affected_by_retagging(retagging_structure)
        if layer_name in affected_by_retagging:
            # We cannot retag a layer that is already being retagged or is parent or enveloped layer 
            # of a retagged layer
            status_msg = affected_by_retagging[layer_name]
            raise PgCollectionException(f"{status_msg.capitalize()}, it cannot be retagged.")

    @staticmethod
    def _retagged_structure_tuple(layer_name: str, struct: dict):
        """Structure tuple used to check that layers created by retagger match the retagged structure."""
        return (layer_name, tuple(struct['attributes']), struct['ambiguous'], struct['parent'],
                struct['enveloping'],
                tuple(struct['span_names']) if struct['span_names'] is not None else None)

    @staticmethod
    def _layer_structure_tuple(layer):
        return (layer.name, tuple(layer.attributes), layer.ambiguous,
                layer.parent if isinstance(layer, Layer) else None,
                layer.enveloping,
                tuple(layer.span_names) if isinstance(layer, RelationLayer) else None)

    @staticmethod
    def _get_layers_affected_by_retagging(retagging_structure):
        """Takes out all layers that are affected by retagging or that are affecting 
           retagging indirectly (retagged layers and their parent and enveloping 
           layers) from the retagging_structure. 
           Returns a dict mapping from affected/affecting layer name to the status 
           message explaining layer's role in the current retagging structure, e.g. 
           f'layer {a!r} is currently being retagged' or 
           f'layer {a!r} is a parent of layer {b!r} currently being retagged'."""
        affected_layers = {}
        for retagged_layer in retagging_structure.keys():
            affected_layers[retagged_layer] = \
                f'layer {retagged_layer!r} is currently being retagged'
            retagged_parent = retagging_structure[retagged_layer]['parent']
            if isinstance(retagged_parent, str):
                affected_layers[retagged_parent] = \
                    f'layer {retagged_parent!r} is a parent of '+\
                    f'layer {retagged_layer!r} currently being retagged'
            retagged_enveloping = retagging_structure[retagged_layer]['enveloping']
            if isinstance(retagged_enveloping, str):
                affected_layers[retagged_enveloping] = \
                    f'layer {retagged_enveloping!r} is enveloped by '+\
                    f'layer {retagged_layer!r} currently being retagged'
        return affected_layers

    def _validate_retagger_against_retagging(self, retagger, retagging_struct: dict):
        """Validates that the retagger is consistent with a registered retagging job."""
        layer_name = retagger.output_layer
        retagger_name = retagger.__class__.__name__
        if retagging_struct['retagger'] != retagger_name:
            raise PgCollectionException( ("Layer {!r} is being retagged by {!r}, not by {!r}.").format(
                                          layer_name, retagging_struct['retagger'], retagger_name) )
        if tuple(retagger.output_attributes) != tuple(retagging_struct['attributes']):
            raise PgCollectionException( ("Retagger's output_attributes {!r} differ from the attributes of the "+\
                                          "retagged layer {!r}: {!r}.").format(tuple(retagger.output_attributes),
                                                                               layer_name,
                                                                               tuple(retagging_struct['attributes'])) )

    def _retag_texts(self, retagger, data_iterator, retagging_struct: dict, query_length_limit: int):
        """Applies retagger on texts from data_iterator and inserts results into the retagged layer table."""
        layer_name = retagger.output_layer
        expected_structure = self._retagged_structure_tuple(layer_name, retagging_struct)
        conn = self.storage.conn
        conn.commit()
        conn.autocommit = False
        collection_text_id = None
        try:
            with CollectionDetachedLayerInserter( self, layer_name,
                                                  query_length_limit=query_length_limit,
                                                  sparse=retagging_struct['sparse'],
                                                  retagged=True ) as buffered_inserter:
                for collection_text_id, text in data_iterator:
                    retagger.retag(text)
                    retagged_layer = text[layer_name]
                    # Check that the retagged layer matches the registered structure
                    layer_structure = self._layer_structure_tuple(retagged_layer)
                    if layer_structure != expected_structure:
                        raise ValueError( ('(!) Mismatching layer structures: '+
                                           'retagged structure in database: {!r} and '+
                                           'structure created by retagger: {!r}').format(expected_structure,
                                                                                         layer_structure) )
                    buffered_inserter.insert(retagged_layer, collection_text_id, key=collection_text_id)
        except Exception as retagging_error:
            if collection_text_id is not None:
                retagging_error_msg = ('Retagging failed at document with id {} '+\
                                       'due to an error: {}.').format(collection_text_id, retagging_error)
            else:
                retagging_error_msg = 'Retagging failed due to an error: {}.'.format(retagging_error)
            logger.error(retagging_error_msg)
            conn.rollback()
            raise
        finally:
            if conn.status == STATUS_BEGIN:
                # no exception, transaction in progress
                conn.commit()

    def start_retagging(self, retagger, sparse=None, layer_template=None, n_blocks=None, create_index=None):
        """Starts retagging of an existing detached layer with the given retagger.

        Validates all necessary conditions, registers the retagging in the retagged
        structure table, and creates an empty retagged layer table which will be
        filled with retagged layers. The old layer remains intact (and usable as
        an input) until the retagging has been finished.
        This method should be called only once, even if the retagging is spread
        among multiple processes/threads (like add_layer(...) is used before
        create_layer_block(...)). Afterwards, use retag_layer_block(...) to retag
        the layer.

        Conditions:
        * the layer must be a detached layer, it cannot have dependent layers
          (layers that have it as a parent or enveloping layer), and it cannot be
          already being retagged;
        * all retagger's input layers must exist in the collection, and none of
          them (except the retagged layer itself) can be currently retagged;
        * the retagged layer must be among the retagger's input layers;

        Note: if the layer has an ngram index, the index will be deleted once the
        retagging is finished. An ngram index for the retagged layer must be added
        after the retagging has been completed, e.g. via create_layer_ngram_index(...).

        :param retagger: Retagger
            Retagger which changes the layer retagger.output_layer.
        :param sparse: bool
            Whether the retagged layer will be a sparse layer.
            If None (default), the sparsity of the old layer will be preserved.
        :param layer_template: Union[Layer, RelationLayer]
            Template of the retagged layer. If not provided, the template is
            derived by applying the retagger on a mock-up Text that contains
            templates of retagger's input layers built from the structure table.
            Attributes of the template must match retagger.output_attributes.
        :param n_blocks: int
            Number of blocks into which the retagging is divided (the module
            of blocks given to retag_layer_block(...)). If provided, block
            modules are validated against it and completion of blocks is
            tracked. If None (default), blocks with any module are allowed.
        :param create_index: bool
            Whether to create an index on the json column of the retagged layer
            after finishing. If None (default), the index will be created if the
            old layer has the index.
        """
        layer_name = self._check_retagging_preconditions(retagger, 'start_retagging')
        if sparse is not None and not isinstance(sparse, bool):
            raise TypeError('(!) Argument sparse should be None or a boolean.')
        if create_index is not None and not isinstance(create_index, bool):
            raise TypeError('(!) Argument create_index should be None or a boolean.')
        if n_blocks is not None and not (isinstance(n_blocks, int) and n_blocks > 0):
            raise ValueError('(!) Argument n_blocks should be None or a positive integer, not {!r}.'.format(n_blocks))
        if self._is_empty:
            raise PgCollectionException("can't retag layer {!r}, the collection is empty".format(layer_name))
        # Preliminary validation (before acquiring the lock)
        self.refresh()
        retagging_structure = self._structure.load_retagging_structure()
        retagged_table_exists = retagged_layer_table_exists(self.storage, self.name, layer_name)
        self._validate_retaggable_layer(retagger, retagging_structure, retagged_table_exists)
        old_struct = self._structure[layer_name]
        if sparse is None:
            sparse = old_struct.get('sparse', False)
        # Create / validate the template
        if layer_template is None:
            layer_template = self._make_retagged_layer_template(retagger)
        self._validate_retagged_layer_template(retagger, layer_template, retagging_structure)
        layer_table = layer_table_name(self.name, layer_name)
        retagged_table = retagged_layer_table_name(self.name, layer_name)
        if create_index is None:
            index_name_base = '%s_relations' if old_struct.get('relation_layer', False) else '%s_spans'
            create_index = index_exists(self.storage, get_index_name_hash(index_name_base % layer_table))
        if self.has_ngram_index(layer_name):
            logger.warning( ('Layer {!r} has an ngram index which will be deleted after the retagging '+\
                             'has been finished. If needed, add the ngram index after the retagging '+\
                             'has been completed via create_layer_ngram_index(...).').format(layer_name) )
        conn = self.storage.conn
        conn.commit()
        conn.autocommit = False
        with conn.cursor() as cur:
            try:
                # EXCLUSIVE locking -- this mode allows only reads from the table
                # can proceed in parallel with a transaction holding this lock mode.
                cur.execute(SQL('LOCK TABLE ONLY {} IN EXCLUSIVE MODE').format(
                    structure_table_identifier(self.storage, self.name)))
                # Refresh the structure & validate conditions again
                # (in case collection has been modified by another process)
                self.refresh(omit_commit=True, omit_rollback=True)
                retagging_structure = \
                    self._structure.load_retagging_structure(omit_commit=True, omit_rollback=True)
                retagged_table_exists = retagged_layer_table_exists(self.storage, self.name, layer_name,
                                                                    omit_commit=True, omit_rollback=True)
                self._validate_retaggable_layer(retagger, retagging_structure, retagged_table_exists)
                old_struct = self._structure[layer_name]
                # Get meta columns of the old layer table (along with their types)
                meta_columns = list(old_struct['meta'] or [])
                meta_columns_with_types = []
                if meta_columns:
                    cur.execute(SQL("SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                                    "WHERE a.attrelid = {}::regclass AND a.attnum > 0 AND NOT a.attisdropped "
                                    "AND a.attname = ANY({}) ORDER BY a.attnum;").format(
                                    Literal(layer_table_identifier(self.storage, self.name, layer_name).as_string(conn)),
                                    Literal(meta_columns)))
                    meta_columns_with_types = cur.fetchall()
                    assert len(meta_columns_with_types) == len(meta_columns), \
                        '(!) Unable to find all meta columns {!r} from the layer table.'.format(meta_columns)
                # A) register retagging in the retagged structure table
                self._structure.register_retagging(layer_template,
                                                   layer_type='detached',
                                                   retagger_name=retagger.__class__.__name__,
                                                   n_blocks=n_blocks,
                                                   meta=meta_columns,
                                                   is_sparse=sparse,
                                                   create_index=create_index,
                                                   omit_commit=True)
                # B) create retagged layer table
                retagged_table_id = retagged_layer_table_identifier(self.storage, self.name, layer_name)
                columns = [SQL('id SERIAL PRIMARY KEY'), SQL('text_id int NOT NULL'), SQL('data jsonb')]
                for col_name, col_type in meta_columns_with_types:
                    columns.append( SQL('{} {}').format(Identifier(col_name), SQL(col_type)) )
                cur.execute(SQL('CREATE TABLE {} ({});').format(retagged_table_id, SQL(', ').join(columns)))
                logger.debug(cur.query.decode())
                cur.execute(SQL("COMMENT ON TABLE {} IS {};").format(retagged_table_id,
                    Literal('retagging of layer {!r} by {} started by {} on {}'.format(layer_name,
                                                                                    retagger.__class__.__name__,
                                                                                    self.storage.user,
                                                                                    time.asctime()))))
                # create text_id index (will be renamed when the table is swapped)
                cur.execute(SQL("CREATE INDEX {index} ON {table} (text_id);").format(
                    index=Identifier( get_index_name_hash('%s__text_id' % retagged_table) ),
                    table=retagged_table_id))
                logger.debug(cur.query.decode())
            except Exception as retagging_start_error:
                conn.rollback()
                raise PgCollectionException("can't start retagging layer {!r}".format(layer_name)) from retagging_start_error
            finally:
                if conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    conn.commit()
        logger.info(f'retagging of layer {layer_name!r} started (retagger: {retagger.__class__.__name__})')

    def retag_layer_block(self, retagger, block, mode=None, query_length_limit=5000000, auto_finish=True):
        """Retags a block of the layer.

        Note: before retagging blocks, the retagging must be started via
        start_retagging(...). This method can be used for parallelizing the
        retagging: each worker retags its own block.
        After the block has been retagged, it will be marked as completed in the
        retagged structure table. If all blocks have been completed and all texts
        of the collection have been retagged, finish_retagging(...) is called
        automatically (unless auto_finish=False).

        :param retagger: Retagger
            Retagger which changes the layer retagger.output_layer. Must have
            the same name and output_attributes as the retagger used in
            start_retagging(...), and it must produce layers of the same structure.
        :param block: Tuple[int, int]
            pair of integers `(module, remainder)`. Only texts with `id % module = remainder`
            are retagged. If n_blocks was given at start_retagging(...), then module must
            be equal to n_blocks.
        :param mode: str
            * None / 'new' - retags all texts inside the block (block must not be
                             retagged yet);
            * 'append'     - retags only those texts of the block which have not been
                             retagged yet (continues an interrupted block);
        :param query_length_limit: int
            soft approximate query length limit in unicode characters, can be exceeded
            by the length of last buffer insert
        :param auto_finish: bool
            if True (default), finishes the retagging automatically if this was the
            last block and all texts have been retagged.
        """
        mode = 'new' if mode is None else mode
        if mode not in {'new', 'append'}:
            raise ValueError(f'(!) Unexpected mode={mode!r}. Please use values "new" or "append".')
        layer_name = self._check_retagging_preconditions(retagger, 'retag_layer_block')
        if not (isinstance(block, (tuple, list)) and len(block) == 2 and \
                all(isinstance(b, int) for b in block) and 0 <= block[1] < block[0]):
            raise ValueError('(!) block must be a pair of integers (module, remainder), '+\
                             'where 0 <= remainder < module, not {!r}.'.format(block))
        block = tuple(block)
        self.refresh()
        retagging_structure = self._structure.load_retagging_structure()
        if layer_name not in retagging_structure:
            raise PgCollectionException( ("Layer {!r} is not being retagged. Use start_retagging(...) "+\
                                          "before retagging blocks.").format(layer_name) )
        if not retagged_layer_table_exists(self.storage, self.name, layer_name):
            raise PgCollectionException( ("Retagged layer table of {!r} is missing. Use abort_retagging(...) "+\
                                          "and start the retagging again.").format(layer_name) )
        retagging_struct = retagging_structure[layer_name]
        self._validate_retagger_against_retagging(retagger, retagging_struct)
        n_blocks = retagging_struct['n_blocks']
        if n_blocks is not None and block[0] != n_blocks:
            raise ValueError( ("(!) Block {!r} does not match the retagging of layer {!r}, which "+\
                               "uses n_blocks={}.").format(block, layer_name, n_blocks) )
        for input_layer in retagger.input_layers:
            if input_layer not in self._structure:
                raise PgCollectionException( ("Retagger's input layer {!r} is missing from this collection, "+\
                                              "cannot apply the retagger.").format(input_layer) )
        block_completed = block[1] in retagging_struct['completed_blocks']
        if block_completed and n_blocks is not None and mode == 'new':
            raise PgCollectionException( ("Block {!r} of layer {!r} has already been retagged.").format(block, layer_name) )
        if mode == 'new':
            # Check that the block has not been (partially) retagged yet
            with self.storage.conn.cursor() as cur:
                cur.execute(SQL('SELECT EXISTS (SELECT 1 FROM {} WHERE text_id % {} = {})').format(
                            retagged_layer_table_identifier(self.storage, self.name, layer_name),
                            Literal(block[0]), Literal(block[1])))
                block_started = cur.fetchone()[0]
            self.storage.conn.commit()
            if block_started:
                raise PgCollectionException( ("Block {!r} of layer {!r} has already been (partially) retagged. "+\
                                              "Use mode='append' to continue retagging of the block.").format(block, layer_name) )
        if not (block_completed and n_blocks is not None):
            query = pg.BlockQuery(*block)
            if mode == 'append':
                query &= MissingRetaggedLayerQuery(retagged_layer=layer_name)
            data_iterator = self.select(query=query, layers=retagger.input_layers)
            logger.info('retagging block {} of the {!r} layer'.format(block, layer_name))
            self._retag_texts(retagger, data_iterator, retagging_struct, query_length_limit)
            logger.info('block {} of the {!r} layer retagged'.format(block, layer_name))
        # Mark the block as completed
        completed_blocks = retagging_struct['completed_blocks']
        if not block_completed:
            try:
                n_blocks, completed_blocks = \
                    self._structure.update_retagging(layer_name, retagger.__class__.__name__, block[1])
            except ValueError:
                # The block was marked as completed by another worker in the meanwhile
                completed_blocks = self._structure.load_retagging_structure()[layer_name]['completed_blocks']
        # Finish automatically if all blocks are completed
        if auto_finish:
            if n_blocks is None or set(range(n_blocks)).issubset(set(completed_blocks)):
                self._finish_retagging(layer_name, finish_only_if_complete=True)

    def retag_layer(self, retagger, sparse=None, layer_template=None, mode=None, progressbar=None,
                          query_length_limit=5000000):
        """Retags an existing detached layer of this collection with the given retagger
        (using a single worker). Starts the retagging, retags all texts and finishes
        the retagging (swaps the retagged layer table with the old layer table).

        See start_retagging(...) for conditions and details of the arguments
        sparse and layer_template.

        :param retagger: Retagger
            Retagger which changes the layer retagger.output_layer.
        :param sparse: bool
            Whether the retagged layer will be a sparse layer. If None (default), the
            sparsity of the old layer will be preserved.
        :param layer_template: Union[Layer, RelationLayer]
            Template of the retagged layer. If not provided, the template will be
            derived automatically (see start_retagging(...) for details).
        :param mode: str
            Specifies how to handle an existing (unfinished) retagging of the layer:
            * None / 'new' - starts a new retagging. If the layer is already being
                             retagged, raises an exception.
            * 'append'     - continues an unfinished retagging: retags only texts that
                             have not been retagged yet, and finishes the retagging.
                             Raises an exception if the layer is not being retagged.
            * 'overwrite'  - discards an unfinished retagging (if any) and starts a new
                             retagging;
        :param progressbar: str
            if 'notebook', display progressbar as a jupyter notebook widget
            if 'unicode', use unicode (smooth blocks) to fill the progressbar
            if 'ascii', use ASCII characters (1-9 #) to fill the progressbar
            else disable progressbar (default)
        :param query_length_limit: int
            soft approximate query length limit in unicode characters, can be exceeded
            by the length of last buffer insert
        """
        mode = 'new' if mode is None else mode
        if mode not in {'new', 'append', 'overwrite'}:
            raise ValueError(f'(!) Unexpected mode={mode!r}. Please use values "new", "append" or "overwrite".')
        layer_name = self._check_retagging_preconditions(retagger, 'retag_layer')
        retagging_structure = self._structure.load_retagging_structure()
        in_progress = layer_name in retagging_structure or \
                      retagged_layer_table_exists(self.storage, self.name, layer_name)
        if in_progress:
            if mode == 'new':
                raise PgCollectionException( ("Layer {!r} is already being retagged. Use mode='append' to "+\
                                              "continue the retagging, or mode='overwrite' to discard it "+\
                                              "and start a new one.").format(layer_name) )
            elif mode == 'overwrite':
                logger.info('discarding unfinished retagging of layer {!r}'.format(layer_name))
                self.abort_retagging(layer_name)
                in_progress = False
        query = None
        if not in_progress:
            if mode == 'append':
                raise PgCollectionException( ("Cannot continue retagging of layer {!r}: the layer is not "+\
                                              "being retagged.").format(layer_name) )
            # mode == 'new': start the retagging
            self.start_retagging(retagger, sparse=sparse, layer_template=layer_template, n_blocks=1)
        else:
            # mode == 'append': continue the retagging
            if layer_name not in retagging_structure:
                raise PgCollectionException( ("Retagged layer table of {!r} exists, but the layer is not "+\
                                              "registered as being retagged. Use mode='overwrite' to start "+\
                                              "a new retagging.").format(layer_name) )
            if layer_template is not None:
                raise ValueError("(!) layer_template cannot be changed while continuing the retagging.")
            if sparse is not None and sparse != retagging_structure[layer_name]['sparse']:
                raise ValueError( ("(!) sparse={!r} differs from the sparsity of the retagging in "+\
                                   "progress ({!r}).").format(sparse, retagging_structure[layer_name]['sparse']) )
            self._validate_retagger_against_retagging(retagger, retagging_structure[layer_name])
            query = MissingRetaggedLayerQuery(retagged_layer=layer_name)
        self.refresh()
        retagging_struct = self._structure.load_retagging_structure()[layer_name]
        data_iterator = self.select(query=query, layers=retagger.input_layers, progressbar=progressbar)
        logger.info('retagging layer {!r}'.format(layer_name))
        self._retag_texts(retagger, data_iterator, retagging_struct, query_length_limit)
        if retagging_struct['n_blocks'] == 1 and 0 not in retagging_struct['completed_blocks']:
            # Mark the (only) block as completed
            self._structure.update_retagging(layer_name, retagger.__class__.__name__, 0)
        self.finish_retagging(layer_name)

    def finish_retagging(self, layer_name: str):
        """Finishes retagging of the given layer.

        Checks that all texts of the collection have been retagged, and then
        swaps the retagged layer table with the old layer table (in a single
        transaction): drops the old layer table (and its ngram index table, if
        it exists), renames the retagged layer table, updates the structure of
        the layer, and removes the layer from the retagged structure table.
        If required, creates the index on the json column of the new layer table.

        Note: retag_layer_block(...) calls this method automatically if it detects
        that all blocks have been completed. Use this method if automatic finishing
        was not possible (e.g. n_blocks was not specified, auto_finish was switched
        off, or a worker was interrupted after it inserted all of its data).
        """
        self._finish_retagging(layer_name, finish_only_if_complete=False)

    def _finish_retagging(self, layer_name: str, finish_only_if_complete: bool=False) -> bool:
        """Finishes retagging of the given layer.
           If finish_only_if_complete is set, then returns False instead of raising an
           exception if the retagging is incomplete or has already been finished by
           someone else. Returns True if the retagging was finished.
        """
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist, can't finish retagging".format(self.name))
        self.storage.raise_if_view_based('finish_retagging')
        if self.version < '4.0':
            raise PgCollectionException( ("Retagging layers is not supported in collection version {!r}. "+\
                                          "Version 4.0+ is required.").format(self.version) )
        layer_table = layer_table_name(self.name, layer_name)
        layer_table_id = layer_table_identifier(self.storage, self.name, layer_name)
        retagged_table = retagged_layer_table_name(self.name, layer_name)
        retagged_table_id = retagged_layer_table_identifier(self.storage, self.name, layer_name)
        schema_id = Identifier(self.storage.schema)
        conn = self.storage.conn
        conn.commit()
        conn.autocommit = False
        ngram_index_deleted = False
        create_index = False
        with conn.cursor() as cur:
            try:
                cur.execute(SQL('LOCK TABLE ONLY {} IN EXCLUSIVE MODE').format(
                    structure_table_identifier(self.storage, self.name)))
                self.refresh(omit_commit=True, omit_rollback=True)
                retagging_structure = \
                    self._structure.load_retagging_structure(omit_commit=True, omit_rollback=True)
                retagged_table_exists = retagged_layer_table_exists(self.storage, self.name, layer_name,
                                                                    omit_commit=True, omit_rollback=True)
                if layer_name not in retagging_structure or not retagged_table_exists:
                    if finish_only_if_complete and layer_name not in retagging_structure and not retagged_table_exists:
                        # Already finished (e.g. by another worker)
                        conn.rollback()
                        return False
                    if layer_name not in retagging_structure and not retagged_table_exists:
                        raise PgCollectionException("Layer {!r} is not being retagged.".format(layer_name))
                    elif layer_name not in retagging_structure:
                        raise PgCollectionException( ("Layer {!r} is not registered as being retagged, "+\
                                                      "but the retagged layer table exists. Use abort_retagging(...) "+\
                                                      "to remove the table.").format(layer_name) )
                    else:
                        raise PgCollectionException( ("Retagged layer table of {!r} is missing. Use abort_retagging(...) "+\
                                                      "and start the retagging again.").format(layer_name) )
                if layer_name not in self._structure or self._structure[layer_name]['layer_type'] != 'detached':
                    raise PgCollectionException( "Detached layer {!r} is missing from the collection.".format(layer_name) )
                retagging_struct = retagging_structure[layer_name]
                # Block insertions into the retagged table: wait until all writers have committed
                cur.execute(SQL('LOCK TABLE ONLY {} IN EXCLUSIVE MODE').format(retagged_table_id))
                # Check that all texts have been retagged
                cur.execute(SQL('SELECT count(*) FROM {}').format(retagged_table_id))
                retagged_count = cur.fetchone()[0]
                cur.execute(SQL('SELECT count(*) FROM {}').format(collection_table_identifier(self.storage, self.name)))
                texts_count = cur.fetchone()[0]
                if retagged_count != texts_count:
                    if finish_only_if_complete:
                        conn.rollback()
                        logger.info( ('retagging of layer {!r} cannot be finished yet: {} of {} texts '+\
                                      'have been retagged').format(layer_name, retagged_count, texts_count) )
                        return False
                    raise PgCollectionException( ("Cannot finish retagging of layer {!r}: only {} of {} texts have "+\
                                                  "been retagged. Use retag_layer_block(..., mode='append') or "+\
                                                  "retag_layer(..., mode='append') to retag the missing texts.").format(
                                                  layer_name, retagged_count, texts_count) )
                if retagging_struct['sparse']:
                    # Remove rows of empty layers
                    cur.execute(SQL('DELETE FROM {} WHERE data IS NULL').format(retagged_table_id))
                    logger.debug(cur.query.decode())
                else:
                    cur.execute(SQL('SELECT EXISTS (SELECT 1 FROM {} WHERE data IS NULL)').format(retagged_table_id))
                    if cur.fetchone()[0]:
                        raise PgCollectionException( ("Retagged layer table of non-sparse layer {!r} unexpectedly "+\
                                                      "contains rows with NULL data.").format(layer_name) )
                # Carry over values of meta columns from the old table
                meta_columns = list(retagging_struct['meta'] or [])
                if meta_columns:
                    cur.execute(SQL('UPDATE {new} SET {assignments} FROM {old} WHERE {new}."text_id" = {old}."text_id"').format(
                        new=retagged_table_id, old=layer_table_id,
                        assignments=SQL(', ').join([SQL('{col} = {old}.{col}').format(col=Identifier(col), old=layer_table_id) \
                                                    for col in meta_columns])))
                    logger.debug(cur.query.decode())
                # Find out names of the primary key index and the id sequence (old and new table)
                def _pkey_and_sequence_names(table_id):
                    regclass = Literal(table_id.as_string(conn))
                    cur.execute(SQL("SELECT conname FROM pg_constraint WHERE conrelid = {}::regclass "
                                    "AND contype = 'p'").format(regclass))
                    pkey = cur.fetchone()
                    cur.execute(SQL("SELECT s.relname FROM pg_class s JOIN pg_depend d ON d.objid = s.oid "
                                    "WHERE d.refobjid = {}::regclass AND s.relkind = 'S'").format(regclass))
                    seq = cur.fetchone()
                    return (pkey[0] if pkey else None), (seq[0] if seq else None)
                old_pkey, old_seq = _pkey_and_sequence_names(layer_table_id)
                new_pkey, new_seq = _pkey_and_sequence_names(retagged_table_id)
                # Drop the old layer table (and its ngram index table)
                ngram_index_exists = layer_ngrams_table_exists(self.storage, self.name, layer_name,
                                                               omit_commit=True, omit_rollback=True)
                cur.execute(SQL('DROP TABLE {}').format(layer_table_id))
                logger.debug(cur.query.decode())
                if ngram_index_exists:
                    cur.execute(SQL('DROP TABLE {}').format(layer_ngrams_table_identifier(self.storage, self.name, layer_name)))
                    logger.debug(cur.query.decode())
                    ngram_index_deleted = True
                # Swap: rename the retagged table and its indexes / sequence
                cur.execute(SQL('ALTER TABLE {} RENAME TO {}').format(retagged_table_id, Identifier(layer_table)))
                logger.debug(cur.query.decode())
                cur.execute(SQL('ALTER INDEX {}.{} RENAME TO {}').format(schema_id,
                    Identifier( get_index_name_hash('%s__text_id' % retagged_table) ),
                    Identifier( get_index_name_hash('%s__text_id' % layer_table) )))
                if old_pkey is not None and new_pkey is not None and old_pkey != new_pkey:
                    cur.execute(SQL('ALTER INDEX {}.{} RENAME TO {}').format(schema_id,
                                    Identifier(new_pkey), Identifier(old_pkey)))
                if old_seq is not None and new_seq is not None and old_seq != new_seq:
                    cur.execute(SQL('ALTER SEQUENCE {}.{} RENAME TO {}').format(schema_id,
                                    Identifier(new_seq), Identifier(old_seq)))
                cur.execute(SQL("COMMENT ON TABLE {} IS {};").format(layer_table_id,
                    Literal('created by {} on {} (retagged by {})'.format(self.storage.user, time.asctime(),
                                                                         retagging_struct['retagger']))))
                # Update structure of the layer & remove the retagging entry
                cur.execute(SQL('UPDATE {structure} SET attributes = r.attributes, span_names = r.span_names, '
                                'ambiguous = r.ambiguous, sparse = r.sparse, parent = r.parent, enveloping = r.enveloping, '
                                'meta = r.meta, layer_type = r.layer_type, serialisation_module = r.serialisation_module, '
                                'layer_template = r.layer_template FROM {retagged} r '
                                'WHERE {structure}.layer_name = r.layer_name AND r.layer_name = {layer}').format(
                                structure=structure_table_identifier(self.storage, self.name),
                                retagged=retagged_structure_table_identifier(self.storage, self.name),
                                layer=Literal(layer_name)))
                logger.debug(cur.query.decode())
                assert cur.rowcount == 1, '(!) Failed to update the structure of layer {!r}'.format(layer_name)
                create_index = bool(retagging_struct['create_index'])
                self._structure.remove_retagging(layer_name, omit_commit=True)
            except Exception:
                conn.rollback()
                raise
            finally:
                if conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    conn.commit()
        self.refresh()
        if ngram_index_deleted:
            logger.warning( ('ngram index of the layer {!r} was deleted. If needed, add the ngram index '+\
                             'to the retagged layer via create_layer_ngram_index(...).').format(layer_name) )
        if create_index:
            self.create_layer_index(layer_name, index_type='data')
        logger.info('retagging of layer {!r} finished'.format(layer_name))
        return True

    def abort_retagging(self, layer_name: str):
        """Discards an unfinished retagging of the given layer: drops the retagged
           layer table and removes the layer from the retagged structure table.
           The old layer remains unchanged.
        """
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist, can't abort retagging".format(self.name))
        self.storage.raise_if_view_based('abort_retagging')
        conn = self.storage.conn
        conn.commit()
        conn.autocommit = False
        with conn.cursor() as cur:
            try:
                cur.execute(SQL('LOCK TABLE ONLY {} IN EXCLUSIVE MODE').format(
                    structure_table_identifier(self.storage, self.name)))
                retagging_structure = \
                    self._structure.load_retagging_structure(omit_commit=True, omit_rollback=True)
                retagged_table_exists = retagged_layer_table_exists(self.storage, self.name, layer_name,
                                                                    omit_commit=True, omit_rollback=True)
                if layer_name not in retagging_structure and not retagged_table_exists:
                    raise PgCollectionException("Layer {!r} is not being retagged.".format(layer_name))
                if retagged_table_exists:
                    cur.execute(SQL('DROP TABLE {}').format(
                        retagged_layer_table_identifier(self.storage, self.name, layer_name)))
                    logger.debug(cur.query.decode())
                if layer_name in retagging_structure:
                    self._structure.remove_retagging(layer_name, omit_commit=True)
            except Exception:
                conn.rollback()
                raise
            finally:
                if conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    conn.commit()
        logger.info('retagging of layer {!r} aborted'.format(layer_name))

    def delete_layer(self, layer_name, cascade=False):
        # Check collection status
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist, can't delete layer {!r}".format(
                self.name, layer_name))

        self.storage.raise_if_view_based('delete_layer')

        # Check deletable layer
        if layer_name not in self._structure:
            raise PgCollectionException("collection does not have a layer {!r}".format(layer_name))
        if self._structure[layer_name]['layer_type'] == 'attached':
            raise PgCollectionException("can't delete attached layer {!r}".format(layer_name))

        # Find out dependent layers of the given layer
        dependent_layers = []
        dependent_layers_with_ngrams = []
        cur_layers = [layer_name]
        while len(cur_layers) > 0:
            layer = cur_layers.pop()
            if self.has_ngram_index(layer):
                dependent_layers_with_ngrams.append( layer )
            for layer2, struct in self._structure.structure.items():
                if layer2 in dependent_layers:
                    continue
                if layer == struct['enveloping'] or layer == struct['parent']:
                    cur_layers.append( layer2 )
            dependent_layers.insert(0, layer)
        deletable_layers = dependent_layers
        if len(deletable_layers) > 1 and not cascade:
            dependents = [ln for ln in deletable_layers if ln != layer_name]
            raise PgCollectionException(("can't delete layer {!r}; "+ \
                                         "there are dependent layers: {!r}; "+ \
                                         'set cascade=True to remove layer '+ \
                                         'along with its dependents.').format(layer_name, dependents))
        if len(dependent_layers_with_ngrams) > 0 and not cascade:
            raise PgCollectionException(("can't delete layer {!r}; "+ \
                                         "the following dependent layers also have ngram tables: {!r}; "+ \
                                         'set cascade=True to remove layer '+ \
                                         'along with its dependents, including ngram tables.').format(layer_name, dependent_layers_with_ngrams))
        # Check whether deletable layers are affected by retagging
        retagging_structure = self._structure.load_retagging_structure()
        affected_by_retagging = \
            PgCollection._get_layers_affected_by_retagging(retagging_structure)
        if layer_name in affected_by_retagging:
            status_msg = affected_by_retagging[layer_name]
            raise PgCollectionException(f"can't delete layer {layer_name!r}, {status_msg}. "+ \
                                         "abort retagging first, then delete the layer.")
        for layer in deletable_layers:
            if layer in affected_by_retagging:
                status_msg = affected_by_retagging[layer]
                raise PgCollectionException(f"can't delete layer {layer!r}, {status_msg}. "+ \
                                             "abort retagging first, then delete the layer.")
        # Delete layers from structure table
        # a) get layer types
        deletable_layer_types = {}
        for layer in deletable_layers:
            deletable_layer_types[layer] = self._structure[layer]['layer_type']
        # b) delete table entries 
        with self.storage.conn.cursor() as cur:
            try:
                # Prepare for deletion
                self.storage.conn.commit()
                self.storage.conn.autocommit = False
                structure_table_id = structure_table_identifier(self.storage, self.name)
                # EXCLUSIVE locking -- this mode allows only reads from the table 
                # can proceed in parallel with a transaction holding this lock mode.
                # Prohibit all other modification operations such as delete, insert, 
                # update, create index.
                # (https://www.postgresql.org/docs/9.4/explicit-locking.html)
                cur.execute(SQL('LOCK TABLE ONLY {} IN EXCLUSIVE MODE').format(structure_table_id))

                # Refresh the structure
                self.refresh(omit_commit=True, omit_rollback=True)

                for layer in deletable_layers:
                    # Validate conditions again (in case collection has been modified by another thread)
                    if layer not in self._structure:
                        raise PgCollectionException("collection does not have a layer {!r}".format(layer_name))
                    # Test for existence of the layer table
                    if not layer_table_exists(self.storage, self.name, layer, layer_type=deletable_layer_types[layer], 
                                                                                 omit_commit=True, omit_rollback=True):
                        raise PgCollectionException(
                            "The table for the {} layer {!r} does not exist.".format(deletable_layer_types[layer], layer))
                    # Delete layer (omit commit to avoid releasing a lock)
                    self._structure.delete_layer(layer, omit_commit=True)
            except Exception:
                self.storage.conn.rollback()
                raise
            finally:
                if self.storage.conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    self.storage.conn.commit()
        # Delete layer tables
        for layer in deletable_layers:
            drop_layer_table(self.storage, self.name, layer, layer_type=deletable_layer_types[layer])
            logger.info('layer deleted: {!r}'.format(layer))
        # Delete ngram layer tables (if any exists)
        for layer in dependent_layers_with_ngrams:
            drop_layer_ngrams_table(self.storage, self.name, layer)
            logger.info('layer ngrams table deleted: {!r}'.format(layer))

    def has_layer(self, layer_name, layer_type=None):
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist".format( self.name ))
        if layer_type is None:
            return layer_name in self._structure
        else:
            return layer_name in self.get_layer_names_by_type(layer_type=layer_type)

    def is_sparse(self, layer_name):
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist".format( self.name ))
        if not self.has_layer(layer_name):
            raise ValueError('collection does not have layer {!r}'.format(layer_name))
        return self._structure[layer_name]['sparse'] if 'sparse' in self._structure[layer_name] else False

    def is_relation_layer(self, layer_name):
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist".format( self.name ))
        if not self.has_layer(layer_name):
            raise ValueError('collection does not have layer {!r}'.format(layer_name))
        return (self._structure[layer_name]).get('relation_layer', False)

    def has_ngram_index(self, layer_name):
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist".format( self.name ))
        if not self.has_layer(layer_name):
            raise ValueError('collection does not have layer {!r}'.format(layer_name))
        else:
            return layer_ngrams_table_exists(self.storage, self.name, layer_name)

    def get_layer_names_by_type(self, layer_type:str='attached'):
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist".format( self.name ))
        if layer_type not in pg.PostgresStorage.ALL_LAYER_TYPES:
            raise PgCollectionException("Unexpected layer type {!r}. Supported layer types are: {!r}".format(layer_type, \
                                                                     pg.PostgresStorage.ALL_LAYER_TYPES))
        layer_names = []
        for layer in self._structure:
            cur_layer_type = self._structure[layer]['layer_type']
            if cur_layer_type == layer_type:
                layer_names.append( layer )
        return layer_names

    def get_layer_meta(self, layer_name):
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist".format( self.name ))
        
        if layer_name not in self.layers:
            raise PgCollectionException("Collection does not have the layer {!r}".format(layer_name))

        with self.storage.conn.cursor() as c:
            columns = ['id', 'text_id'] + self._structure[layer_name]['meta']

            c.execute(SQL('SELECT {} FROM {};').format(
                SQL(', ').join(map(Identifier, columns)),
                layer_table_identifier(self.storage, self.name, layer_name)))
            data = c.fetchall()
            return pandas.DataFrame(data=data, columns=columns)

    def get_sparse_layer_template(self, layer_name, as_json=True):
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist".format( self.name ))

        if not self.is_sparse(layer_name):
            raise ValueError('layer {!r} is not sparse'.format(layer_name))

        layer_template_dict = self._structure[layer_name]['layer_template_dict']
        layer_template = dict_to_layer(layer_template_dict) if layer_template_dict is not None else None
        if as_json:
            layer_template_json = layer_to_json(layer_template) if layer_template is not None else None
        return layer_template_json if as_json else layer_template

    def export_layer(self, layer, attributes, collection_meta=None, table_name=None, progressbar=None, mode='NEW', \
                           key_attributes=['id', 'text_id', 'span_nr', 'span_start', 'span_end']):
        """
        Exports annotations from the given layer to a separate table.
        
        By default, the exported span layer table has the following columns:
        * id -- annotation id (unique in the whole collection);
        * text_id -- text's id in the collection;
        * span_nr -- span's index in the layer;
        * span_start -- span's start index in the text;
        * span_end   -- span's end index in the text;
        and the exported relation layer table has the columns:
        * id -- annotation id (unique in the whole collection);
        * text_id -- text's id in the collection;
        * relation_nr -- relation's index in the layer;
        * f'{span_name}_start' and f'{span_name}_end' columns for each named span;
        
        Optionally, if attributes is set, then there will be a separate 
        column for each layer attribute. And if collection_meta is set, 
        then there will be an additional column for each metadata field.
        
        Mode=='APPEND' can be used to append to an existing table. 
        However, it is responsibility of the user to ensure that the 
        existing export table has correct structure / columns, and 
        that the export will not produce any duplicate entries 
        (technically, you can create duplicates, because there is no 
         duplicate checking).

        The layer table will be created in the self.storage.schema.
        TODO: add a possibility to use a different schema 

        Parameters:
        
        :param layer: str
            Name of the layer to be exported. 
            Must be an existing layer of this collection.
        :param attributes: List[str]
            Attributes of the layer which will be exported.
            For each attribute, a separate table column will
            be created.
            In case of a span layer, you can also use attribute 
            names 'text' and 'enclosing_text' to export values 
            of span.text and span.enclosing_text, respectively. 
            However, if the span layer already has attributes 
            named 'text' or 'enclosing_text', then values of 
            these attributes will be exported instead. 
        :param collection_meta: List[str]
            Collection's metadata fields to be exported. 
            For each metadata field, a separate table column 
            will be created.
            Default: None
        :param table_name: str
            (Optional) Name for the export table. If not provided,
            then table name will be formatted as:
             '{}__{}__export'.format(collection_name, layer_name)
            Default: None
        :param progressbar: str
            (Optional) Whether the progressbar is used on iteration.
            Possible values: [None, 'ascii', 'notebook']
            Default: None
        :param  mode: str
            If mode=='NEW', then creates a new export table (and
            throws an expection if the table already exists). 
            If mode=='APPEND', then appends to an existing table 
            (and throws an expection if the table does not exist).
            Default: 'NEW'
        :param key_attributes: List[str]
            Key attributes are always added as columns to the exported 
            table. Normally, you wouldn't need to change this parameter. 
            Change it only when you know what you are doing. 
            Default: ['id', 'text_id', 'span_nr', 'span_start', 'span_end'] 
        """
        if not self.exists():
            raise PgCollectionException("collection {!r} does not exist, can't export layer {!r}".format(
                self.name, layer))

        self.storage.raise_if_view_based('export_layer')

        if not isinstance(mode, str) or mode.upper() not in ['NEW', 'APPEND']:
            raise ValueError('(!) Mode {!r} not supported. Use {!r} or {!r}.'.format( mode, 'NEW', 'APPEND' ))
        mode = mode.upper()

        if not self.has_layer(layer):
            raise ValueError("collection {!r} does not have layer {!r}".format(self.name, layer))

        export_relation_layer = self.is_relation_layer(layer)

        if collection_meta is None:
            collection_meta = []

        if table_name is None:
            table_name = '{}__{}__export'.format(self.name, layer)
        table_identifier = pg.table_identifier(storage=self.storage, table_name=table_name)

        # Validate key_attributes (span layer)
        legal_key_attributes = ['id', 'text_id', 'span_nr', 'span_start', 'span_end']
        for key_attr in key_attributes:
            if key_attr not in legal_key_attributes:
                raise AttributeError(f'(!) Unexpected key_attribute {key_attr!r}. '+\
                                     f'Please use only key_attributes from: {legal_key_attributes!r}')

        layer_attributes = self._structure[layer]['attributes']
        # Validate attributes
        for attr in attributes:
            if attr not in layer_attributes and attr not in ['text', 'enclosing_text']:
                raise AttributeError(f'(!) Layer {layer!r} does not have attribute {attr!r}. '+\
                                     f'Available attributes: {layer_attributes!r}')

        # Validate that at least some attributes have been specified
        if not key_attributes and not attributes and not collection_meta:
            raise AttributeError(f'(!) Cannot export layer {layer!r}: no attributes specified. ')

        logger.info('preparing to export {!r} layer with attributes {!r}'.format(layer, attributes))

        if not export_relation_layer:
            # span layer
            columns = []
            for key_attr in key_attributes:
                if key_attr == 'id':
                    columns.append( ('id', 'serial PRIMARY KEY') )
                else:
                    # 'text_id', 'span_nr', 'span_start', 'span_end'
                    columns.append( (key_attr, 'int NOT NULL') )
            columns.extend((attr, 'text') for attr in attributes)
            columns.extend((attr, 'text') for attr in collection_meta)
        else:
            # relation layer
            columns = [
                ('id', 'serial PRIMARY KEY'),
                ('text_id', 'int NOT NULL'),
                ('relation_nr', 'int NOT NULL'),
            ]
            for span_name in self.structure[layer]['span_names']:
                columns.append( ('{}_start'.format(span_name), 'int') )
                columns.append( ('{}_end'.format(span_name), 'int') )
            columns.extend((attr, 'text') for attr in attributes)
            columns.extend((attr, 'text') for attr in collection_meta)

        # Check for the existence of the table
        create_table = True
        if table_exists(self.storage, table_name):
            if mode == 'NEW':
                raise PgCollectionException( ('Exported layer table {!r} already exists. Please use '+
                                              'mode="APPEND" to append to the existing table.').format(table_name) )
            else:
                logger.info('appending to an existing export table')
                create_table = False
                # TODO: check that the old export table has the approriate columns
        else:
            if mode == 'APPEND':
                raise PgCollectionException( ('Exported layer table {!r} does not exist, cannot use '+
                                              'mode="APPEND". Please use mode="NEW" to create a new '+
                                              'table.').format(table_name) )

        if create_table:
            # Create new table
            columns_sql = SQL(",\n").join(SQL("{} {}").format(Identifier(n), SQL(t)) for n, t in columns)
            assert self.storage.conn.autocommit == False
            self.storage.conn.commit()
            with self.storage.conn.cursor() as c:
                try:
                    logger.debug(c.query)
                    c.execute(SQL("CREATE TABLE {} ({});").format(table_identifier,
                                                                  columns_sql))
                    logger.debug(c.query)
                    c.execute(SQL("COMMENT ON TABLE {} IS {};").format(table_identifier,
                                                                       Literal('created by {} on {}'.format(self.storage.user,
                                                                                                            time.asctime()))))
                    logger.debug(c.query)
                except Exception:
                    self.storage.conn.rollback()
                    raise
                finally:
                    if self.storage.conn.status == STATUS_BEGIN:
                        # no exception, transaction in progress
                        self.storage.conn.commit()
                    
        texts = self.select(layers=[layer], progressbar=progressbar, collection_meta=collection_meta, keep_all_texts=False)
        i = 0
        initial_rows = 0
        if mode == 'APPEND':
            # Get the number of inserted rows so far
            initial_rows = count_rows(self.storage, table_identifier=table_identifier)
            # Shift id to the last inserted row
            i = initial_rows
        with BufferedTableInsert( self.storage.conn, table_identifier, columns=[c[0] for c in columns]) as buffered_inserter:
            for entry in texts:
                if len( collection_meta ) > 0:
                    text_id, text, meta = entry
                else:
                    text_id, text = entry
                if not export_relation_layer:
                    # export span layer
                    for span_nr, span in enumerate( text[layer] ):
                        for annotation in span.annotations:
                            i += 1
                            values = []
                            for key_attr in key_attributes:
                                if key_attr == 'id':
                                    values.append( i )
                                elif key_attr == 'text_id':
                                    values.append( text_id )
                                elif key_attr == 'span_nr':
                                    values.append( span_nr )
                                elif key_attr == 'span_start':
                                    values.append( span.start )
                                elif key_attr == 'span_end':
                                    values.append( span.end )
                            for attr in attributes:
                                if attr in layer_attributes:
                                    values.append( annotation[attr] )
                                elif attr == 'text':
                                    values.append( span.text )
                                elif attr == 'enclosing_text':
                                    values.append( span.enclosing_text )
                            values.extend( [meta[k] for k in collection_meta] )
                            buffered_inserter.insert( values )
                else:
                    # export relation layer
                    for relation_nr, relation in enumerate(text[layer]):
                        for annotation in relation.annotations:
                            i += 1
                            values = [ i, text_id, relation_nr ]
                            for span_name in self.structure[layer]['span_names']:
                                named_span = relation[span_name]
                                if named_span is not None:
                                    values.append(named_span.start)
                                    values.append(named_span.end)
                                else:
                                    values.append(None)
                                    values.append(None)
                            values.extend( [annotation[attr] for attr in attributes] )
                            values.extend( [meta[k] for k in collection_meta] )
                            buffered_inserter.insert( values )

        logger.info('{} annotations exported to "{}"."{}"'.format(i-initial_rows, self.storage.schema, table_name))

    def _repr_html_(self):
        if not self.exists():
            return ('<p style="color:red">{self.__class__.__name__} {self.name!r} does not exist!</p><br/> '+\
                    'Likely reason: the collection has been deleted from the database.'
                   ).format(self=self)
        
        if self.version < '3.0':
            structure_columns = ['layer_type', 'attributes', 'ambiguous', 'parent', 'enveloping', 'meta']
        elif self.version < '4.0':
            structure_columns = ['layer_type', 'attributes', 'ambiguous', 'sparse', 'parent', 'enveloping', 'meta']
        else:
            structure_columns = ['layer_type', 'relation_layer', 'attributes', 'span_names', 'ambiguous', \
                                 'sparse', 'parent', 'enveloping', 'meta']
        if self._is_empty:
            structure_html = '<br/>unknown'
        else:
            structure_html = pandas.DataFrame.from_dict(self._structure.structure,
                                                        orient='index',
                                                        columns=structure_columns
                                                        ).to_html()
        meta_html = ''
        if self.meta is not None:
            if self.meta.columns:
                meta_html = pandas.DataFrame.from_dict(self.meta.column_types,
                                                       orient='index',
                                                       columns=['data type']
                                                       ).to_html()
            else:
                meta_html = 'This collection has no metadata.<br/>'
        return ('<b>{self.__class__.__name__}</b><br/>'
                '<b>name:</b> {self.name}<br/>'
                '<b>storage:</b> {self.storage}<br/>'
                '<b>count objects:</b> {count}<br/>'
                '<b>Metadata</b><br/>{meta_html}'
                '<b>Layers</b>{struct_html}'
                ).format(self=self, count=len(self), meta_html=meta_html, struct_html=structure_html)
