import sqlite3
import unittest
import newsroom


class NewsroomTests(unittest.TestCase):
    def setUp(self):
        self.con=sqlite3.connect(':memory:'); self.con.row_factory=sqlite3.Row
        self.con.execute('CREATE TABLE accounts(account_name TEXT,enabled INTEGER)')
        self.con.execute("INSERT INTO accounts VALUES('publisher',1)")
        newsroom.init(self.con); self.con.commit()
        self.data={'event_id':'a'*64,'article_id':'1','profile':'publisher','article_url':'https://news.example/post/story','title':'A factual headline','caption':'A factual caption'}

    def tearDown(self): self.con.close()

    def submit(self):
        with self.con: return newsroom.submit(self.con,self.data,'a'*64,{'news.example'})

    def test_duplicate_delivery_creates_one_task_for_one_profile(self):
        self.submit(); self.submit()
        self.assertEqual(1,self.con.execute('SELECT count(*) FROM newsroom_tasks').fetchone()[0])
        self.assertEqual('pending_review',self.con.execute('SELECT status FROM newsroom_tasks').fetchone()[0])

    def test_unknown_profile_wrong_origin_and_conflicting_replay_are_refused(self):
        self.data['profile']='unknown'
        with self.assertRaises(ValueError): self.submit()
        self.data['profile']='publisher'; self.data['article_url']='https://evil.example/story'
        with self.assertRaises(ValueError): self.submit()
        self.data['article_url']='https://news.example/post/story'; self.submit()
        self.data['caption']='changed'
        with self.assertRaises(ValueError): self.submit()

    def test_manual_approval_and_confirmation_are_separate_audited_steps(self):
        self.submit()
        with self.assertRaises(ValueError):
            with self.con: newsroom.transition(self.con,'a'*64,'published','https://truthsocial.com/@publisher/posts/1')
        with self.con: newsroom.transition(self.con,'a'*64,'approved')
        with self.assertRaises(ValueError):
            with self.con: newsroom.transition(self.con,'a'*64,'published','https://example.com/fake')
        with self.con: newsroom.transition(self.con,'a'*64,'published','https://truthsocial.com/@publisher/posts/1')
        self.assertEqual(3,self.con.execute('SELECT count(*) FROM newsroom_history').fetchone()[0])


if __name__=='__main__': unittest.main()
