<?php

namespace App\Http\Controllers;

use Illuminate\Http\Request;
use App\Models\ReplyProcessTypeMgmt;
use Illuminate\Support\Facades\Validator;

class ReplyProcessTypeMgmtController extends Controller
{
    public function index(Request $request)
    {
        $search = $request->input('search');

        // 允許排序的欄位白名單
        $allowedSortColumns = [
            'process_id',
            'process_code',
            'process_name',
            'review_status',
            'process_status'
        ];

        // 取得目前的排序欄位與方向，預設使用 process_id 降冪
        $sort = $request->input('sort', 'process_id');
        $order = $request->input('order', 'desc');
        $order = strtolower($order) === 'asc' ? 'asc' : 'desc';

        $query = ReplyProcessTypeMgmt::query();

        // 搜尋邏輯
        if ($search) {
            $query->where(function ($q) use ($search) {
                $q->where('process_code', 'like', "%{$search}%")
                  ->orWhere('process_name', 'like', "%{$search}%");
            });
        }

        // 動態排序
        if (in_array($sort, $allowedSortColumns)) {
            $query->orderBy($sort, $order);
        } else {
            $query->orderBy('process_id', 'desc');
        }

        // 分頁並保留搜尋與排序參數
        $process = $query->paginate(10)->withQueryString();

        return view('process.index', compact('process', 'search'));
    }

    public function create()
    {
        return view('process.create');
    }

    public function store(Request $request)
    {
        $validator = Validator::make($request->all(), [
            'process_code'   => 'required|unique:reply_process_type_mgmt,process_code|max:50',
            'process_name'   => 'required|max:100',
            'review_status'  => 'nullable|in:0,1,2,3',
            'process_status' => 'required|in:0,1',
        ], [
            'process_code.required'    => '請填寫此欄位',
            'process_code.unique'      => '處理程式 ID 已存在，請重新輸入',
            'process_code.max'         => '資料過長，請重新輸入',
            'process_status.required'  => '請勾選此欄位',
        ]);

        if ($validator->fails()) {
            return redirect()->back()->withErrors($validator)->withInput();
        }

        ReplyProcessTypeMgmt::create([
            'process_code'   => $request->process_code,
            'process_name'   => $request->process_name,
            'review_status'  => $request->review_status ?? '0',
            'process_status' => $request->process_status,
        ]);

        return redirect()->route('process.index')->with('success', '處理程式新增成功！');
    }

    public function edit($id)
    {
        $process = ReplyProcessTypeMgmt::findOrFail($id);
        return view('process.edit', compact('process'));
    }

    public function update(Request $request, $id)
    {
        // 1. 驗證資料
        $request->validate([
            'process_code'   => 'required|max:50',
            'process_name'   => 'required|max:100',
            'review_status'  => 'nullable|in:0,1,2,3',
            'process_status' => 'required|in:0,1',
        ]);

        // 2. 找到資料
        $process = ReplyProcessTypeMgmt::findOrFail($id);
        
        // 3. 執行更新
        $process->update([
            'process_code'   => $request->process_code,
            'process_name'   => $request->process_name,
            'review_status'  => $request->review_status ?? $process->review_status,
            'process_status' => $request->process_status,
        ]);

        // 4. 回傳列表
        return redirect()->route('process.index')->with('success', '處理程式資料已更新！');
    } 
    
    public function destroy($id)
    {
        $process = ReplyProcessTypeMgmt::findOrFail($id);
        $process->delete();

        return redirect()->route('process.index')->with('success', '處理程式已刪除！');
    }

    public function batchDelete(Request $request)
    {
        // 1. 取得前端傳過來的 ID 陣列 (這些是 process_id)
        $ids = $request->input('ids', []);

        if (empty($ids)) {
            return redirect()->back()->with('error', '請先勾選要刪除的處理程式');
        }

        $successCount = 0;
        $failedNames  = [];
        foreach ($ids as $id) {
            try {
                // 使用 Model 並根據 process_id 尋找
                $process = \App\Models\ReplyProcessTypeMgmt::find($id);
            
                if ($process) {
                    // 抓取「處理程式用途」用於報錯顯示，若無則顯示 ID
                    $name = $process->process_name ?? ('ID:' . $id);
                
                    // 執行刪除
                    $process->delete();
                    $successCount++;
                }
            } catch (\Illuminate\Database\QueryException $e) {
                // 捕捉 SQL Server 的外鍵約束錯誤 (Code 23000)
                if ((string)$e->getCode() === '23000') {
                    $failedNames[] = $name ?? ('ID:' . $id);
                } else {
                    throw $e;
                }
            }
        }

        // 2. 根據結果導回列表頁面
        if (!empty($failedNames)) {
            return redirect()->route('process.index')
                ->with('success', "已刪除部分勾選處理程式！")
                ->with('error', '以下項目已有資料關聯，無法刪除：' . implode('、', $failedNames));
        }

        return redirect()->route('process.index')
            ->with('success', "已刪除勾選處理程式！");
    }
}