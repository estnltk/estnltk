from psycopg2.sql import SQL

from estnltk import logger, Progressbar
from estnltk.converters import dict_to_layer
from estnltk.storage import postgres as pg


class PgSubCollectionFragments:
    """
    Wrapper class that provides read-only access to a subset of a collection.

    The subset is specified by a SQL select statement that is determined by
    - the fragmented layer
    - the selection criterion

    The main usecase for the class is iteration over its elements. 
    It is possible to iterate several times over the subcollection.

    Depending on the configuration attributes, the iterator returns:
    - layer object
    - layer object their index


    TODO: Complete the description

    ISSUES: How one specifies layer meta attributes? Do they come automatically
    retrieving layer meta attributes is not implemented
    """

    def __init__(self, collection: pg.PgCollection, fragmented_layer: str,
                 selection_criterion: pg.WhereClause = None, progressbar: str = None, return_index: bool = True):
        """
        """

        # TODO: Make sure that all objects used by the class are independent copies and cannot be
        #       changed form outside. This might invalidate invariants

        if not collection.exists():
            raise pg.PgCollectionException('collection {!r} does not exist'.format(collection.name))

        self.collection = collection

        if selection_criterion is None:
            self._selection_criterion = pg.WhereClause(collection=self.collection)
        elif isinstance(selection_criterion, pg.WhereClause):
            self._selection_criterion = selection_criterion
        else:
            raise TypeError('unexpected type of selection_criterion: {!r}'.format(type(selection_criterion)))

        self.fragmented_layer = fragmented_layer
        self.progressbar = progressbar
        self.return_index = return_index

        structure = collection._structure
        assert fragmented_layer in structure
        assert structure[fragmented_layer]['layer_type'] in pg.PostgresStorage.TABLED_LAYER_TYPES, \
            structure[fragmented_layer]['layer_type']
        if collection.is_sparse( fragmented_layer ):
            raise NotImplementedError('PgSubCollectionFragments not implemented for sparse layers')

    @property
    def sql_query(self):
        """Returns a SQL select statement that defines the subcollection.
        
        BUGS: This function does not handle fragmented layers correctly.
        We need nested sql queries to combine fragments into single object per text_id
        This must be solved by defining a view during creation of fragmented layers
        or some dark magic query composition.
        """

        # TODO: Simplify query

        fragmented_layer_type = self.collection._structure[self.fragmented_layer]['layer_type']
        fragmented_layer_table_name = None
        if fragmented_layer_type == 'detached':
            fragmented_layer_table_name = pg.layer_table_name(self.collection.name, self.fragmented_layer)
        elif fragmented_layer_type == 'fragmented':
            fragmented_layer_table_name = pg.fragment_table_name(self.collection.name, self.fragmented_layer)
        else:
            raise TypeError(f'(!) Unexpected fragmented layer type {fragmented_layer_type!r}')
        fragmented_layer_table_id = \
            pg.layer_table_identifier( self.collection.storage, self.collection.name, 
                                       self.fragmented_layer, layer_type=fragmented_layer_type )
        

        selected_columns = [SQL('{}."text_id"').format(fragmented_layer_table_id),
                            SQL('{}."data"').format(fragmented_layer_table_id)]

        # Find out which extra tables we need in addition to the fragmented layer table
        required_extra_tables = list(self._selection_criterion.required_tables)
        required_extra_tables.append( fragmented_layer_table_name )
        required_extra_tables = sorted(set(required_extra_tables))

        collection_identifier = pg.collection_table_identifier(self.collection.storage, self.collection.name)

        # All required layers are part of the main collection
        # TODO: is this even possible with Fragmented layers query?
        if not required_extra_tables:
            if self._selection_criterion:
                return SQL("SELECT {} FROM {} WHERE {}").format(SQL(', ').join(selected_columns),
                                                                collection_identifier,
                                                                self._selection_criterion)
            
            return SQL("SELECT {} FROM {}").format(SQL(', ').join(selected_columns), collection_identifier)

        # Build a join clauses to merge required layers by text_id
        required_tables = []
        for table_name in required_extra_tables:
            # Attempt to parse table type and layer name from table name
            table_name_parts = pg.deconstruct_table_name(table_name)
            layer_name = table_name_parts['layer']
            layer_type = table_name_parts['type']
            table_suffix = table_name_parts['suffix']
            # A sanity check
            if layer_name is None and (table_type not in ['detached', 'fragmented']):
                if table_suffix not in pg.AUXILIARY_TABLE_SUFFIXES:
                    extra_msg = f' or with a suffix from {pg.AUXILIARY_TABLE_SUFFIXES!r}' \
                                 if pg.AUXILIARY_TABLE_SUFFIXES else ''
                    raise ValueError(f'(!) Unexpected table name {table!r}. Should '+\
                                     'be either a layer table name or a fragmented '+\
                                     f'layer table name{extra_msg}.')
            if layer_name is not None:
                # A layer table
                required_tables.append( \
                    pg.layer_table_identifier(self.collection.storage, self.collection.name, layer_name, layer_type=layer_type))
            else:
                # An auxiliary table
                assert table_suffix in pg.AUXILIARY_TABLE_SUFFIXES
                required_tables.append( \
                    pg.table_identifier(self.collection.storage, table_name))

        join_condition = SQL(" AND ").join(SQL('{}."id" = {}."text_id"').format(collection_identifier,
                                                                                layer_table_identifier)
                                           for layer_table_identifier in required_tables)

        required_tables = SQL(', ').join((collection_identifier, *required_tables))
        if self._selection_criterion:
            return SQL("SELECT {} FROM {} WHERE {} AND {}").format(SQL(', ').join(selected_columns),
                                                                   required_tables,
                                                                   join_condition,
                                                                   self._selection_criterion)

        return SQL("SELECT {} FROM {} WHERE {}").format(SQL(', ').join(selected_columns),
                                                        required_tables,
                                                        join_condition)

    @property
    def sql_query_text(self):
        return self.sql_query.as_string(self.collection.storage.conn)

    @property
    def sql_count_query(self):
        # TODO: Do not stress SQL analyzer write a flat query for it
        return SQL('SELECT count(*) FROM ({}) AS a').format(self.sql_query)

    @property
    def sql_count_query_text(self):
        return self.sql_count_query.as_string(self.collection.storage.conn)

    def select(self, additional_constraint: pg.WhereClause = None):
        """
        Returns a new subcollection that satisfies additional constraints.

        TODO: Document its usages
        """

        if additional_constraint is None:
            return self

        return PgSubCollectionFragments(collection=self.collection,
                                        selection_criterion=self._selection_criterion & additional_constraint,
                                        fragmented_layer=self.fragmented_layer,
                                        progressbar=self.progressbar,
                                        return_index=self.return_index)

    __read_fragments_cursor_counter = 0

    def __iter__(self):
        """
        Yields all subcollection elements ordered by the text_id 

        Depending on self.return_index and self.meta_attributes yields either
        - layer
        - text_id, layer
        - layer, meta
        - text_id, layer, meta

        The value of these configuration attributes is fixed before starting the iteration.
        """

        # TODO: Correct code
        # Check that somebody else has not deleted the collection
        if not self.collection.exists():
            raise pg.PgCollectionException('collection {!r} has been unexpectedly deleted'.format(self.collection.name))

        with self.collection.storage.conn.cursor() as c:
            c.execute(self.sql_count_query)
            logger.debug(c.query.decode())
            total = next(c)[0]

        self.__class__.__read_fragments_cursor_counter += 1
        cur_name = 'layer_fragments_read_{}'.format(self.__class__.__read_fragments_cursor_counter)

        with self.collection.storage.conn.cursor(cur_name, withhold=True) as c:
            c.execute(self.sql_query)
            logger.debug(c.query.decode())
            data_iterator = Progressbar(iterable=c, total=total, initial=0, progressbar_type=self.progressbar)

            # Cash configuration attributes to protect against unexpected changes during iteration
            return_index = self.return_index
            for row in data_iterator:
                text_id = row[0]
                data_iterator.set_description('text_id: {}'.format(text_id), refresh=False)

                layer = dict_to_layer(row[1])

                if return_index:
                    yield text_id, layer
                else:
                    yield layer

    def __repr__(self):
        return ('{self.__class__.__name__}('
                'collection: {self.collection.name!r}, '
                'fragmented_layer={self.fragmented_layer!r}, '
                'progressbar={self.progressbar!r}, '
                'return_index={self.return_index})').format(self=self)
