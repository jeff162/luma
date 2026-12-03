import { describe, it, expect } from 'vitest'

import { isAmazonExportHeader } from '../amazonDetect.js'

const ORDERS_HEADER = 'order id,order url,items,to,date,total,shipping,shipping_refund,gift,tax,refund,payments'
const ITEMS_HEADER = 'order id,order url,order date,quantity,description,item url,price,subscribe & save,ASIN,category'

describe('isAmazonExportHeader', () => {
  it('recognizes both AZAD exports', () => {
    expect(isAmazonExportHeader(ORDERS_HEADER)).toBe(true)
    expect(isAmazonExportHeader(ITEMS_HEADER)).toBe(true)
  })

  it('recognizes a layout the server may not read, so the Amazon form can say what is missing', () => {
    expect(isAmazonExportHeader('order id,order url,quantity,item name')).toBe(true)
  })

  it('strips a UTF-8 BOM on the first header cell and ignores case', () => {
    expect(isAmazonExportHeader('\uFEFF' + ORDERS_HEADER)).toBe(true)
    expect(isAmazonExportHeader(ITEMS_HEADER.toUpperCase())).toBe(true)
  })

  it('rejects an unrelated CSV header', () => {
    expect(isAmazonExportHeader('date,amount,description,memo')).toBe(false)
    expect(isAmazonExportHeader('order id,amount')).toBe(false)
    expect(isAmazonExportHeader('')).toBe(false)
    expect(isAmazonExportHeader(null)).toBe(false)
  })
})
