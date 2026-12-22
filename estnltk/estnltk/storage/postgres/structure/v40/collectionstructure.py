from typing import Union

import json

from psycopg2.sql import SQL, Literal
from psycopg2.extensions import STATUS_BEGIN

from estnltk import logger
from estnltk.converters import layer_to_json
from estnltk_core import Layer
from estnltk_core import RelationLayer
from estnltk.storage import postgres as pg


__version__ = '4.0'


class CollectionStructure(pg.CollectionStructureBase):

    def __init__(self, collection):
        super().__init__(collection, __version__)
        self._base_columns = ['id', 'data', 'hidden']

    # =================================================
    #   Layer tagging (creation of new layers)         
    # =================================================

    def create_layer_info_table(self):
        storage = self.collection.storage
        storage.raise_if_view_based('create_layer_info_table')
        table = pg.table_identifier(storage, pg.structure_table_name(self.collection.name))
        temporary = SQL('TEMPORARY') if storage.temporary else SQL('')
        with storage.conn.cursor() as c:
            try:
                c.execute(SQL('CREATE {temporary} TABLE {table} ('
                              'layer_name text primary key, '
                              'attributes text[] not null, '
                              'span_names text[], '
                              'ambiguous bool not null, '
                              'sparse bool not null, '
                              'parent text, '
                              'enveloping text, '
                              'meta text[], '
                              'layer_type text not null, '
                              'serialisation_module text, '
                              'layer_template jsonb);').format(temporary=temporary,
                                                      table=table))
            except Exception:
                storage.conn.rollback()
                raise
            finally:
                if storage.conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    storage.conn.commit()
                    logger.debug(c.query.decode())

    def _remove_spans_from_layer_template_json( self, layer_json: str ):
        '''
        Removes spans from the template layer.
        The template layer must be given as a JSON string.
        Returns a JSON string of the layer (with no spans or relations).
        '''
        layer_dict = json.loads(layer_json)
        if 'spans' in layer_dict.keys():
            layer_dict['spans'] = []
        elif 'relations' in layer_dict.keys():
            layer_dict['relations'] = []
        return json.dumps(layer_dict, ensure_ascii=False)

    def insert(self, layer: Union[Layer, RelationLayer], layer_type: str, meta: dict = None, loader: str = None, is_sparse: bool = False):
        self.collection.storage.raise_if_view_based('insert layer')
        self._modified = True
        # Layer's sparsity attributes
        if not isinstance(is_sparse, bool):
            raise TypeError('(!) Argument is_sparse should be a boolean.')
        if layer_type == 'attached':
            # an attached layer cannot be sparse
            is_sparse = False
        layer_template_json = None
        if is_sparse:
            layer_template_json = layer_to_json(layer)
            if len(layer) > 0:
                # Hack: remove spans from the layer (we need an empty template)
                layer_template_json = self._remove_spans_from_layer_template_json( layer_template_json )
        # Meta attributes
        meta = list(meta or [])
        # Note: currently, span_names encodes layer class. 
        # If span_names is None, then we have Layer, otherwise we have RelationLayer;
        if isinstance(layer, RelationLayer) and (layer.span_names is None or len(layer.span_names) == 0):
            # Sanity guard: relation layer cannot have zero-length span_names
            raise ValueError('(!) Unexpectedly relation layer {!r} has no named spans'.format(layer.name))
        span_names = list(layer.span_names) if isinstance(layer, RelationLayer) else None
        with self.collection.storage.conn.cursor() as c:
            try:
                # Attribute parent is not available for RelationLayer
                parent = layer.parent if isinstance(layer, Layer) else None
                c.execute(SQL("INSERT INTO {} (layer_name, attributes, span_names, ambiguous, sparse, parent, enveloping, meta, layer_type, serialisation_module, layer_template) "
                              "VALUES ({}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {});").format(
                    pg.structure_table_identifier(self.collection.storage, self.collection.name),
                    Literal(layer.name),
                    Literal(list(layer.attributes)),
                    Literal(span_names),
                    Literal(layer.ambiguous),
                    Literal(is_sparse),
                    Literal(parent),
                    Literal(layer.enveloping),
                    Literal(meta),
                    Literal(layer_type),
                    Literal(layer.serialisation_module),
                    Literal(layer_template_json),
                )
                )
            except Exception:
                self.collection.storage.conn.rollback()
                raise
            finally:
                if self.collection.storage.conn.status == STATUS_BEGIN:
                    # no exception, transaction in progress
                    self.collection.storage.conn.commit()
                    logger.debug(c.query.decode())

    def load(self, update_structure:bool =False, omit_commit: bool=False, omit_rollback: bool=False):
        if not self.collection.exists(omit_commit=omit_commit, omit_rollback=omit_rollback):
            return None
        structure = {}
        with self.collection.storage.conn.cursor() as c:
            c.execute(SQL("SELECT layer_name, attributes, span_names, ambiguous, sparse, parent, enveloping, meta, layer_type, serialisation_module, layer_template "
                          "FROM {};").
                      format(pg.structure_table_identifier(self.collection.storage, self.collection.name)))

            for row in c.fetchall():
                structure[row[0]] = {'attributes': tuple(row[1]),
                                     'span_names': tuple(row[2]) if row[2] is not None else None,
                                     'ambiguous': row[3],
                                     'sparse': row[4],
                                     'parent': row[5],
                                     'enveloping': row[6],
                                     'meta': row[7],
                                     'layer_type': row[8],
                                     'serialisation_module': row[9],
                                     'layer_template_dict': row[10],
                                     'relation_layer': row[2] is not None
                                     }
                # Validate that 'layer_template_dict' was automatically converted to dict. 
                # If it is still a string, something went wrong with the data conversion in 
                # SQL fetching (or at the initial insertion into the database)
                layer_template_dict = structure[row[0]]['layer_template_dict']
                if layer_template_dict is not None:
                    if not isinstance( layer_template_dict, dict ):
                        raise TypeError( ('(!) Failed loading layer {!r} structure: layer_template_dict '+\
                                          'should be dict, not {}.').format( row[0], type(layer_template_dict) ) )
        if update_structure:
            self._structure = structure
            self._modified = False
        return structure

    # =================================================
    #   Layer retagging (changing existing layers)     
    # =================================================

    def create_retagged_layer_info_table(self, omit_commit: bool=False):
        storage = self.collection.storage
        storage.raise_if_view_based('create_retagged_layer_info_table')
        table = pg.retagged_structure_table_identifier(storage, self.collection.name)
        temporary = SQL('TEMPORARY') if storage.temporary else SQL('')
        with storage.conn.cursor() as c:
            try:
                c.execute(SQL('CREATE {temporary} TABLE {table} ('
                              'layer_name text primary key, '
                              'attributes text[] not null, '
                              'span_names text[], '
                              'ambiguous bool not null, '
                              'sparse bool not null, '
                              'parent text, '
                              'enveloping text, '
                              'meta text[], '
                              'layer_type text not null, '
                              'serialisation_module text, '
                              'layer_template jsonb, '
                              'retagger text, '        # retagger class name
                              'create_index bool, '    # whether to create an index after completion
                              'n_blocks int, '         # number of blocks; can be null
                              'completed_blocks int[]' # list of completed blocks; can be null
                              ');').format(temporary=temporary,
                                                     table=table))
            except Exception:
                storage.conn.rollback()
                raise
            finally:
                if storage.conn.status == STATUS_BEGIN:
                    logger.debug(c.query.decode())
                    if not omit_commit: # commit can be omitted to avoid releasing a lock
                        # no exception, transaction in progress
                        storage.conn.commit()

    def register_retagging(self, layer, layer_type: str, retagger_name: str, n_blocks: int=1, meta: dict = None, 
                                 loader: str = None, is_sparse: bool = False, create_index: bool = False, 
                                 omit_commit: bool=False):
        storage = self.collection.storage
        storage.raise_if_view_based('register retagging')
        # Layer's sparsity attributes
        if not isinstance(is_sparse, bool):
            raise TypeError('(!) Argument is_sparse should be a boolean.')
        if not isinstance(create_index, bool):
            raise TypeError('(!) Argument create_index should be a boolean.')
        if layer_type != 'detached':
            # attached or fragmented layers cannot be retagged
            raise ValueError(f'(!) {layer_type.capitalize()} layer {layer.name!r} cannot be retagged. '+\
                              'Only detached layers can be retagged. ')
        # Check existence of the layer
        # (note: avoid reloading the structure, as it would make a commit and release locks)
        current_structure = self._structure if self._structure is not None and not self._modified else \
                            self.load(omit_commit=omit_commit, omit_rollback=omit_commit)
        if current_structure is not None and layer.name not in current_structure:
            raise pg.PgCollectionException(f"The layer {layer.name!r} does not exist. Cannot register retagging.")
        layer_template_json = None
        if is_sparse:
            layer_template_json = layer_to_json(layer)
            if len(layer) > 0:
                # Hack: remove spans from the layer (we need an empty template)
                layer_template_json = self._remove_spans_from_layer_template_json( layer_template_json )
        # Meta attributes
        meta = list(meta or [])
        # Note: currently, span_names encodes layer class. 
        # If span_names is None, then we have Layer, otherwise we have RelationLayer;
        if isinstance(layer, RelationLayer) and (layer.span_names is None or len(layer.span_names) == 0):
            # Sanity guard: relation layer cannot have zero-length span_names
            raise ValueError('(!) Unexpectedly relation layer {!r} has no named spans'.format(layer.name))
        span_names = list(layer.span_names) if isinstance(layer, RelationLayer) else None
        # Retagging properties
        if not isinstance(retagger_name, str) or len(retagger_name) == 0:
            raise TypeError('(!) Argument retagger_name must be a non-empty string.')
        assert n_blocks is None or (isinstance(n_blocks, int) and n_blocks > 0), \
            f'(!) Parameter n_blocks must be None or a positive integer.'
        if not pg.retagged_structure_table_exists(storage, self.collection.name, 
                                                  omit_commit=omit_commit, omit_rollback=omit_commit):
            # Create a new retagged structure table
            self.create_retagged_layer_info_table(omit_commit=omit_commit)
        # Insert retaggable layer
        with storage.conn.cursor() as c:
            try:
                # Attribute parent is not available for RelationLayer
                parent = layer.parent if isinstance(layer, Layer) else None
                c.execute(SQL("INSERT INTO {} (layer_name, attributes, span_names, ambiguous, sparse, parent, enveloping, meta, "
                              "layer_type, serialisation_module, layer_template, retagger, create_index, n_blocks, completed_blocks) "
                              "VALUES ({}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {});").format(
                    pg.retagged_structure_table_identifier(storage, self.collection.name),
                    Literal(layer.name),
                    Literal(list(layer.attributes)),
                    Literal(span_names),
                    Literal(layer.ambiguous),
                    Literal(is_sparse),
                    Literal(parent),
                    Literal(layer.enveloping),
                    Literal(meta),
                    Literal(layer_type),
                    Literal(layer.serialisation_module),
                    Literal(layer_template_json),
                    Literal(retagger_name),
                    Literal(create_index),
                    Literal(n_blocks),
                    SQL("'{}'::int[]"),
                ))
            except Exception:
                storage.conn.rollback()
                raise
            finally:
                if storage.conn.status == STATUS_BEGIN:
                    logger.debug(c.query.decode())
                    if not omit_commit: # commit can be omitted to avoid releasing a lock
                        # no exception, transaction in progress
                        storage.conn.commit()

    def update_retagging(self, layer_name: str, retagger_name: str, completed_block: int, omit_commit: bool=False, omit_rollback: bool=False):
        storage = self.collection.storage
        storage.raise_if_view_based('update retagging')
        retag_structure = self.load_retagging_structure(omit_commit=omit_commit, omit_rollback=omit_rollback)
        if layer_name not in retag_structure.keys():
            raise pg.PgCollectionException(f"The layer {layer_name!r} is not being retagged. Cannot update the structure.")
        layer_retag_structure = retag_structure[layer_name]
        struct_retagger = layer_retag_structure['retagger']
        if struct_retagger != retagger_name:
            # Sanity check: is the retagger name correct
            raise pg.PgCollectionException(f"The layer {layer.name!r} is not being retagged by {retagger_name!r}, but by {struct_retagger!r}.")
        n_blocks = layer_retag_structure['n_blocks']
        if n_blocks is not None and not int(completed_block) < int(n_blocks):
            raise ValueError(f'(!) Invalid value completed_block={completed_block}. completed_block must be smaller than n_blocks={n_blocks}.')
        completed_blocks = list(layer_retag_structure['completed_blocks'] or [])
        if int(completed_block) in completed_blocks:
            # Sanity check: hasn't the block already been marked as completed?
            retagged_struct_table = pg.retagged_structure_table_name(self.collection.name)
            raise ValueError(f'(!) Block {completed_block} is already marked as completed in {retagged_struct_table!r}. '+\
                             f' Completed blocks: {completed_blocks!r}. ')
        # Update completed_blocks in the table: mark the given block as completed.
        # Note: the update is made with a single atomic statement, so that parallel 
        # workers updating the same row at the same time cannot overwrite each other's 
        # updates. 
        completed_blocks.append( completed_block )
        with storage.conn.cursor() as c:
            try:
                c.execute(SQL("UPDATE {table} SET completed_blocks = array_append(COALESCE(completed_blocks, '{{}}'::int[]), {block}) "
                              "WHERE layer_name = {layer} AND NOT ({block} = ANY(COALESCE(completed_blocks, '{{}}'::int[]))) "
                              "RETURNING n_blocks, completed_blocks").format(
                    table=pg.retagged_structure_table_identifier(storage, self.collection.name), 
                    block=Literal(int(completed_block)), 
                    layer=Literal(layer_name) 
                ))
                result = c.fetchone()
                if result is None:
                    # Block was marked as completed by someone else in the meanwhile
                    # ( normally, this shouldn't happen )
                    raise ValueError(f'(!) Block {completed_block} has already been marked as completed. ')
            except Exception:
                storage.conn.rollback()
                raise
            finally:
                if storage.conn.status == STATUS_BEGIN:
                    logger.debug(c.query.decode())
                    if not omit_commit:
                        # no exception, transaction in progress
                        storage.conn.commit()
        return result[0], list(result[1])

    def load_retagging_structure(self, update_structure:bool =False, omit_commit: bool=False, omit_rollback: bool=False):
        if not self.collection.exists(omit_commit=omit_commit, omit_rollback=omit_rollback):
            return None
        structure = {}
        storage = self.collection.storage
        if not pg.retagged_structure_table_exists(storage, self.collection.name, 
                                                  omit_commit=omit_commit, omit_rollback=omit_rollback):
            # There are no layers currently being retagged
            return structure
        with storage.conn.cursor() as c:
            c.execute(SQL("SELECT layer_name, attributes, span_names, ambiguous, sparse, parent, enveloping, meta, layer_type, serialisation_module, "
                          "layer_template, retagger, create_index, n_blocks, completed_blocks FROM {};").
                      format(pg.retagged_structure_table_identifier(storage, self.collection.name)))

            for row in c.fetchall():
                structure[row[0]] = {'attributes': tuple(row[1]),
                                     'span_names': tuple(row[2]) if row[2] is not None else None,
                                     'ambiguous': row[3],
                                     'sparse': row[4],
                                     'parent': row[5],
                                     'enveloping': row[6],
                                     'meta': row[7],
                                     'layer_type': row[8],
                                     'serialisation_module': row[9],
                                     'layer_template_dict': row[10],
                                     'relation_layer': row[2] is not None,
                                     'retagger': row[11], 
                                     'create_index': row[12],
                                     'n_blocks': row[13],
                                     'completed_blocks': list(row[14]) if row[14] is not None else [],
                                     }
                # Validate that 'layer_template_dict' was automatically converted to dict. 
                # If it is still a string, something went wrong with the data conversion in 
                # SQL fetching (or at the initial insertion into the database)
                layer_template_dict = structure[row[0]]['layer_template_dict']
                if layer_template_dict is not None:
                    if not isinstance( layer_template_dict, dict ):
                        raise TypeError( ('(!) Failed loading layer {!r} retagged structure: layer_template_dict '+\
                                          'should be dict, not {}.').format( row[0], type(layer_template_dict) ) )
        if not omit_commit:
            # make a commit to avoid 'idle in transaction' status
            storage.conn.commit()
        if update_structure:
            # Note: retagging structure is kept separately from the main structure
            self._retagging_structure = structure
        return structure