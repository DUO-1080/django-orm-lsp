"""e2e 用的固定模式样例：反向访问器、双下划线、related_query_name。"""
from .models import Author, Book


def author_detail(request, pk):
    author = Author.objects.get(pk=pk)
    books = author.book_set.all()
    co_authored = author.coauthored.all()
    profile = author.profile
    qs = Book.objects.filter(author__name__icontains="x")
    co = Author.objects.filter(co__id=1)
    tagged = Book.objects.filter(tags__books__isnull=False)
    return books, co_authored, profile, qs, co, tagged
