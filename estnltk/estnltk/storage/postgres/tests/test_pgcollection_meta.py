"""Tests PgCollectionMeta functionality.

Requires ~/.pgpass file with database connection settings to `test_db` database.
Schema/table creation and read/write rights are required.
"""
import random
import unittest
from collections import OrderedDict

from psycopg2.errors import DuplicateSchema

from estnltk import Text
from estnltk import get_logger_with_tqdm_handler

from estnltk.storage import postgres as pg
from estnltk.storage.postgres import PostgresStorage
from estnltk.storage.postgres import delete_schema
from estnltk.storage.postgres.collection_meta import PgCollectionMeta
from estnltk.storage.postgres.collection_meta_selection import PgCollectionMetaSelection


logger = get_logger_with_tqdm_handler('DEBUG')


def get_random_collection_name():
    return 'collection_{}'.format(random.randint(1, 1000000))


class TestPgCollectionMeta(unittest.TestCase):
    def setUp(self):
        schema = "test_schema"
        self.storage = PostgresStorage(pgpass_file='~/.pgpass', schema=schema, dbname='test_db', \
                                       create_schema_if_missing=True)

    def tearDown(self):
        delete_schema(self.storage)
        self.storage.close()

    def test_collection_meta_columns(self):
        collection_name = get_random_collection_name()
        collection = self.storage.add_collection( collection_name, 
                          meta=OrderedDict([('text_id', 'int'), 
                                            ('text_name', 'str'),
                                            ('text_letter', 'str'),
                                            ('missing_metadata', 'str')]) )
        letters = 'ABCDEFGHIJ'
        with collection.insert() as collection_insert:
            # Add Text-s that all define 'text_id', 'text_name' and 'text_letter',
            # but don't define 'missing_metadata'
            for i in range(len(letters)):
                text_str = 'See on {}. tekst.'.format(i+1)
                collection_insert( Text( text_str ), 
                                   meta_data={'text_id': i,
                                              'text_name': '{}. tekst.'.format(i+1),
                                              'text_letter': letters[i]} )
            # Now, add one last text that has a redundant key in meta_data. 
            # This should raise a warning about lost metadata, because there 
            # is no metadata column for the key
            final_text_str = 'See on {}. tekst.'.format(len(letters)+1)
            with self.assertWarnsRegex(UserWarning, \
                                       r"Metadata item \('text_letter_lower', 'k'\) was "+
                                        "lost during the text object insertion"):
                collection_insert( Text( final_text_str ), 
                                   meta_data={'text_id': len(letters),
                                              'text_name': '{}. tekst.'.format(len(letters)+1),
                                              'text_letter': 'K', 
                                              'text_letter_lower': 'k'} )

        meta = collection.meta
        assert isinstance(meta, PgCollectionMeta)
        
        # Assert metadata columns can be retrieved
        assert meta.columns == ['text_id', 'text_name', 'text_letter', 'missing_metadata']
        # Assert metadata column types can be retrieved
        assert meta.column_types == OrderedDict([('text_id', 'integer'), ('text_name', 'text'),
                                                 ('text_letter', 'text'), ('missing_metadata', 'text')])
        self.storage.delete_collection(collection.name)

    def test_collection_meta_columns_empty(self):
        collection_name = get_random_collection_name()
        # Create collection without any metadata
        collection = self.storage.add_collection( collection_name )
        with collection.insert() as collection_insert:
            for i in range(10):
                text_str = 'See on {}. tekst.'.format(i+1)
                collection_insert(Text( text_str ))
        meta = collection.meta
        assert isinstance(meta, PgCollectionMeta)
        
        # Assert metadata columns returns empty list
        assert meta.columns == []
        # Assert metadata column types are empty
        assert meta.column_types == OrderedDict([])
        self.storage.delete_collection(collection.name)

    def test_collection_meta_select_single_index(self):
        collection_name = get_random_collection_name()
        collection = self.storage.add_collection( collection_name, 
                          meta=OrderedDict([('text_id', 'int'), 
                                            ('text_name', 'str'),
                                            ('text_letter', 'str'),
                                            ('missing_metadata', 'str')]) )
        letters = 'ABCDEFGHIJ'
        with collection.insert() as collection_insert:
            for i in range(len(letters)):
                text_str = 'See on {}. tekst.'.format(i+1)
                collection_insert( Text( text_str ).tag_layer('words'), 
                                   meta_data={'text_id': i,
                                              'text_name': '{}. tekst.'.format(i+1),
                                              'text_letter': letters[i]} )
        meta = collection.meta
        assert isinstance(meta, PgCollectionMeta)
        
        # Select single item with all available metadata
        assert meta[0] == {'text_id': 0, 
                           'text_name': '1. tekst.', 
                           'text_letter': 'A', 
                           'missing_metadata': None}
        assert meta[9] == {'text_id': 9, 
                           'text_name': '10. tekst.', 
                           'text_letter': 'J', 
                           'missing_metadata': None}
        
        # Select single item with specific metadata
        assert meta[6, ['text_name', 'text_letter']] == \
                       {'text_name': '7. tekst.', 'text_letter': 'G'}
        assert meta[7, 'text_letter'] == {'text_letter': 'H'}
        assert meta[7, 'text_letter'] == meta[7, ['text_letter']]
        
        # Select single item w/o metadata
        assert meta[8, []] == {}
        
        self.storage.delete_collection(collection.name)


    def test_collection_meta_selection_from_slice(self):
        collection_name = get_random_collection_name()
        collection = self.storage.add_collection( collection_name, 
                          meta=OrderedDict([('text_id', 'int'), 
                                            ('text_name', 'str'),
                                            ('text_letter', 'str'),
                                            ('missing_metadata', 'str')]) )
        letters = 'ABCDEFGHIJ'
        with collection.insert() as collection_insert:
            for i in range(len(letters)):
                text_str = 'See on {}. tekst.'.format(i+1)
                collection_insert( Text( text_str ).tag_layer('words'), 
                                   meta_data={'text_id': i,
                                              'text_name': '{}. tekst.'.format(i+1),
                                              'text_letter': letters[i]} )
        
        meta = collection.meta
        assert isinstance(meta, PgCollectionMeta)
        
        # Assert that slice returns iterable
        assert isinstance(meta[1:3], PgCollectionMetaSelection)
        
        # Select slice over metadata over all available metadata columns
        assert list(meta[1:3]) == [{'text_id': 1, 'text_name': '2. tekst.', 
                                    'text_letter': 'B', 'missing_metadata': None}, 
                                   {'text_id': 2, 'text_name': '3. tekst.', 
                                    'text_letter': 'C', 'missing_metadata': None}]
        assert list(meta[1:3]) == list(meta[1:3, ['text_id', 'text_name', 
                                                  'text_letter', 'missing_metadata']])
        
        # Assert that slice returns iterable
        assert isinstance( meta[5:7,['text_name','text_letter']],\
                           PgCollectionMetaSelection )
        
        # Select slice with specific metadata
        assert list(meta[5:7, ['text_name', 'text_letter'] ]) == \
                [{'text_name': '6. tekst.', 'text_letter': 'F'}, \
                 {'text_name': '7. tekst.', 'text_letter': 'G'}]
        assert list(meta[7:10, 'text_letter' ]) == \
                [{'text_letter': 'H'}, {'text_letter': 'I'}, {'text_letter': 'J'}]
        assert list(meta[7:, 'text_letter' ]) == list(meta[7:10, 'text_letter' ])
        assert list(meta[:4, ['text_name'] ]) == \
                [ {'text_name': '1. tekst.'}, {'text_name': '2. tekst.'}, 
                  {'text_name': '3. tekst.'}, {'text_name': '4. tekst.'} ]

        self.storage.delete_collection(collection.name)


    def test_collection_meta_selection_from_list_of_indexes(self):
        collection_name = get_random_collection_name()
        collection = self.storage.add_collection( collection_name, 
                          meta=OrderedDict([('text_id', 'int'), 
                                            ('text_name', 'str'),
                                            ('text_letter', 'str'),
                                            ('missing_metadata', 'str')]) )
        letters = 'ABCDEFGHIJ'
        with collection.insert() as collection_insert:
            for i in range(len(letters)):
                text_str = 'See on {}. tekst.'.format(i+1)
                collection_insert( Text( text_str ).tag_layer('words'), 
                                   meta_data={'text_id': i,
                                              'text_name': '{}. tekst.'.format(i+1),
                                              'text_letter': letters[i]} )
        
        meta = collection.meta
        assert isinstance(meta, PgCollectionMeta)
        
        # Assert that list of indexes returns iterable
        assert isinstance(meta[[3,4,5]], PgCollectionMetaSelection)
        
        # Select items with all available metadata
        assert list(meta[[3,4,5]]) == [{'text_id': 3, 'text_name': '4. tekst.', 
                                        'text_letter': 'D', 'missing_metadata': None},
                                       {'text_id': 4, 'text_name': '5. tekst.', 
                                        'text_letter': 'E', 'missing_metadata': None},
                                       {'text_id': 5, 'text_name': '6. tekst.', 
                                        'text_letter': 'F', 'missing_metadata': None}]
        
        assert list(meta[[3,6]]) == [{'text_id': 3, 'text_name': '4. tekst.', 
                                      'text_letter': 'D', 'missing_metadata': None},
                                     {'text_id': 6, 'text_name': '7. tekst.', 
                                      'text_letter': 'G', 'missing_metadata': None}]
        
        # Assert that list of indexes returns iterable
        assert isinstance(meta[[3,4,5],['text_name','text_letter']], \
                          PgCollectionMetaSelection)
        
        # Select items with specific metadata
        assert list(meta[[2,8,9], ['text_name', 'text_letter']]) == \
            [{'text_name': '3. tekst.', 'text_letter': 'C'},
             {'text_name': '9. tekst.', 'text_letter': 'I'},
             {'text_name': '10. tekst.', 'text_letter': 'J'}]
        assert list(meta[[1,6,9], ['text_letter']]) == \
            [{'text_letter': 'B'}, {'text_letter': 'G'}, {'text_letter': 'J'}]
        
        self.storage.delete_collection(collection.name)

if __name__ == '__main__':
    unittest.main()
