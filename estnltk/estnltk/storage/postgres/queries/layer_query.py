import json
from psycopg2.sql import SQL, Identifier
from typing import Set

from estnltk.storage.postgres import collection_table_identifier
from estnltk.storage.postgres import layer_table_identifier
from estnltk.storage.postgres import layer_table_name
from estnltk.storage.postgres import fragment_table_name
from estnltk.storage.postgres.queries.query import Query


class LayerQuery(Query):
    """Constructs database query to search `layer` objects stored in jsonb format.
       Can be used to search both attached layers and detached layers.
       
       Example. Search lemmas "mis" OR "palju":
       
       q = LayerQuery('morph_analysis', lemma='mis') | \
           LayerQuery('morph_analysis', lemma='palju')
       collection.select( query=q )
       
    """
    __slots__ = ['layer_name', 'kwargs']

    def __init__(self, layer_name, **kwargs):
        if not kwargs:
            raise ValueError('At least one layer attribute is required.')
        self.layer_name = layer_name
        self.kwargs = kwargs

    def _get_layer_type(self, collection: 'PgCollection') -> str:
        # Check for the existence of the layer
        if not collection.has_layer( self.layer_name ):
            raise ValueError('Collection {!r} does not have the layer {!r}'.format(collection.name, self.layer_name))
        return collection.structure[self.layer_name]['layer_type']

    def required_tables(self, collection: 'PgCollection') -> Set[str]:
        layer_type = self._get_layer_type( collection )
        if layer_type == 'detached':
            return { layer_table_name(collection.name, self.layer_name) }
        elif layer_type == 'fragmented':
            return { fragment_table_name(collection.name, self.layer_name) }
        # attached layer: stored in the collection table, nothing to join
        return set()

    def eval(self, collection: 'PgCollection'):
        collection_name = collection.name
        storage = collection.storage
        layer_type = self._get_layer_type( collection )
        is_attached = (layer_type == 'attached')
        is_relation_layer = collection.is_relation_layer(self.layer_name)
        if is_attached:
            # attached layer
            table = collection_table_identifier(storage, collection_name)
            if not is_relation_layer:
                # span layer
                pat = SQL("""{table}."data"->'layers' @> '[{{"name": {layer}, "spans": [{{"annotations": [{condition}]}}]}}]'""")
            else:
                # relation layer
                pat = SQL("""{table}."data"->'relation_layers' @> '[{{"name": {layer}, "relations": [{{"annotations": [{condition}]}}]}}]'""")
            return pat.format(table=table, layer=Identifier(self.layer_name), condition=SQL(json.dumps(self.kwargs)))
        else:
            # detached or fragmented layer
            table = layer_table_identifier(storage, collection_name, self.layer_name, layer_type=layer_type)
            if not is_relation_layer:
                # span layer
                pat = SQL("""{table}.data @> '{{"spans": [{{"annotations": [{condition}]}}]}}'""")
            else:
                # relation layer
                pat = SQL("""{table}.data @> '{{"relations": [{{"annotations": [{condition}]}}]}}'""")
            return pat.format(table=table, condition=SQL(json.dumps(self.kwargs)))
