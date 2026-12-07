from psycopg2.sql import SQL
from typing import Set

"""
The module provides tools to compose boolean queries.

Supports nested disjunctive ("|") and conjunction ("&") queries, e.g.

    q = ( SimpleQuery(city='Bristol') | SimpleQuery(city='London') ) & SimpleQuery(country='UK')

Client code is expected to subclass a base query class `Query` and implement `eval` method.
See `SimpleQuery` for example.
"""


class Node:
    """Base class for operations and leaf nodes"""

    def __and__(self, other):
        """And operation with "&" operator"""
        return And(self, other)

    def __or__(self, other):
        """Or operation with "|" operator"""
        return Or(self, other)

    def eval(self, collection: 'PgCollection'):
        """Operations and leaf nodes should implement it"""
        raise NotImplementedError()


class BinaryOperation(Node):
    def __init__(self, left, right):
        self.left, self.right = left, right

    def required_tables(self, collection: 'PgCollection') -> Set[str]:
        """Returns union of tables required by the left and right operands."""
        return set(self.left.required_tables(collection)) | \
               set(self.right.required_tables(collection))

class And(BinaryOperation):
    def eval(self, collection: 'PgCollection'):
        return SQL("({} AND {})").format(self.left.eval(collection),
                                         self.right.eval(collection))

class Or(BinaryOperation):
    def eval(self, collection: 'PgCollection'):
        return SQL("({} OR {})").format(self.left.eval(collection),
                                        self.right.eval(collection))

class Query(Node):
    def eval(self, collection: 'PgCollection'):
        """Returns string representation of a (leaf) node"""
        raise NotImplementedError()

    def required_tables(self, collection: 'PgCollection') -> Set[str]:
        """Returns names of the auxiliary tables (e.g. detached layer tables, 
        fragmented layer tables, layer ngram index tables) that must be joined 
        with the collection table so that the SQL returned by `eval(collection)` 
        is valid. The collection table itself is not included."""
        raise NotImplementedError()

# TODO: test or remove
class SimpleQuery(Query):
    """Example implementation of `Query`.
        >>> SimpleQuery(city='London', country='UK').eval()
        >>> "city='London' AND country='UK'"
    """

    def _init__(self, **kwargs):
        self.kwargs = kwargs

    def eval(self, collection: 'PgCollection'):
        return SQL(' AND '.join("%s = '%s'" % (k, v) for k, v in self.kwargs.items()))