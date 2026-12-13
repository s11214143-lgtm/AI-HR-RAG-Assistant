<?php

namespace App\Http\Controllers;

use App\Models\Keyword;
use App\Models\QuestionDocCategory;
use Illuminate\Http\Request;

class KeywordController extends Controller
{
    public function index(Request $request)
    {
        // ★ 修改：只撈出 0 (待審核) 與 1 (已啟用)，把 2 (黑名單) 隱藏起來
        $query = Keyword::whereIn('keyword_status', ['0', '1']);

        if ($request->filled('search')) {
            $query->where('keyword', 'like', '%' . $request->search . '%');
        }

        if ($request->filled('keyword_status')) {
            $query->where('keyword_status', $request->keyword_status);
        }

        $allowedSortColumns = [
            'keyword_num'    => 'keyword_num',
            'keyword'        => 'keyword',
            'qdc_num'        => 'qdc_num',
            'keyword_status' => 'keyword_status',
        ];

        $sort = $request->input('sort', 'keyword_status');
        $order = $request->input('order', 'asc');
        $order = strtolower($order) === 'desc' ? 'desc' : 'asc';

        if (array_key_exists($sort, $allowedSortColumns)) {
            $query->orderBy($allowedSortColumns[$sort], $order);
            if ($sort !== 'keyword_num') {
                $query->orderBy('keyword_num', 'desc');
            }
        } else {
            $query->orderBy('keyword_status', 'asc')
                  ->orderBy('keyword_num', 'desc');
        }

        $keywords = $query->paginate(15)->withQueryString();

        $categories = QuestionDocCategory::orderBy('qdc_num')->get();
        $categoryMap = $categories->pluck('qdc_name', 'qdc_num')->toArray();

        return view('keyword.index', compact('keywords', 'categories', 'categoryMap'));
    }

    public function create()
    {
        // ✅ 改為傳遞完整的 Collection
        $categories = QuestionDocCategory::orderBy('qdc_num')->get();
        return view('keyword.create', compact('categories'));
    }

    public function store(Request $request)
    {
        $request->validate([
            'keyword' => 'required|string|max:100|unique:problem_keyword_info,keyword',
            'qdc_num' => 'required|integer',
            'keyword_status' => 'required|in:0,1'
        ], [
            'keyword.required' => '請輸入關鍵字！',
            'keyword.unique'   => '新增失敗：這個關鍵字已經存在囉！'
        ]);

        Keyword::create([
            'keyword' => trim($request->keyword),
            'qdc_num' => $request->qdc_num,
            'keyword_status' => $request->keyword_status
        ]);

        return redirect()->route('keyword.index')->with('success', "關鍵字「{$request->keyword}」新增成功！");
    }

    public function approve(Request $request, $keyword_num)
    {
        $request->validate([
            'qdc_num' => 'required|integer'
        ]);

        $keyword = Keyword::findOrFail($keyword_num);
        $keyword->update([
            'qdc_num' => $request->qdc_num,
            'keyword_status' => '1'
        ]);

        return back()->with('success', "關鍵字「{$keyword->keyword}」已成功核准並啟用！");
    }

    public function update(Request $request, $keyword_num)
    {
        $request->validate([
            'qdc_num' => 'required|integer'
        ]);

        $keyword = Keyword::findOrFail($keyword_num);
        $keyword->update([
            'qdc_num' => $request->qdc_num
        ]);

        return back()->with('success', "關鍵字「{$keyword->keyword}」的類別已更新！");
    }

    public function destroy($keyword_num)
    {
        // ★ 修改：從 delete() 改成 update 狀態為 2
        $keyword = Keyword::findOrFail($keyword_num);
        $keyword->update(['keyword_status' => '2']);
        
        return back()->with('success', '關鍵字已刪除 (已轉入黑名單隱藏)！');
    }

    public function batchDelete(Request $request)
    {
        if ($request->filled('ids')) {
            $ids = explode(',', $request->ids);
            // ★ 修改：從 delete() 改成 update 狀態為 2
            Keyword::whereIn('keyword_num', $ids)->update(['keyword_status' => '2']);
            return back()->with('success', '已刪除勾選關鍵字 (已轉入黑名單隱藏)！');
        }
        return back()->with('error', '請先勾選要刪除的關鍵字');
    }
}